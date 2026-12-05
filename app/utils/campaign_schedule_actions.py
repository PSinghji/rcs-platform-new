"""Cancel and reschedule for scheduled campaigns (shared by portal and API v1)."""
import logging

from fastapi import HTTPException
from pymongo import ReturnDocument

from app.database import campaigns_col, messages_col
from app.redis_client import redis_client
from app.utils.scheduling import (
    EDIT_CUTOFF,
    STATUS_CANCELLED,
    STATUS_SCHEDULED,
    ScheduleError,
    resolve_schedule,
    to_object_id,
    user_can_access_campaign,
    utc_now,
)
from app.utils.wallet import refund_campaign_charge

logger = logging.getLogger("rcs_schedule")


def campaign_lock(campaign_id):
    # Same lock the producer holds while inserting a chunk, so cancel/release
    # never interleave with a half-inserted batch.
    return redis_client.lock(f"rcs:campaign_producer:{campaign_id}", timeout=600)


def _load_campaign_for(campaign_id, user):
    oid = to_object_id(campaign_id)
    campaign = campaigns_col.find_one({"_id": oid}) if oid else None
    if not user_can_access_campaign(campaign, user):
        raise HTTPException(status_code=404, detail="Campaign not found")
    return campaign


def _not_editable(campaign):
    status = campaign.get("status")
    if status == STATUS_CANCELLED:
        return HTTPException(status_code=409, detail="Campaign is already cancelled")
    if status != STATUS_SCHEDULED:
        return HTTPException(status_code=409, detail="Only scheduled campaigns that have not started can be changed")
    return HTTPException(status_code=409, detail="Campaign is about to start and can no longer be changed")


def reschedule_campaign(campaign_id, new_time, user, *, naive_is_ist):
    campaign = _load_campaign_for(campaign_id, user)
    try:
        scheduled_at = resolve_schedule(new_time, naive_is_ist=naive_is_ist)
    except ScheduleError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if scheduled_at is None:
        raise HTTPException(status_code=400, detail="scheduled_at is required")

    now = utc_now()
    updated = campaigns_col.find_one_and_update(
        {
            "_id": campaign["_id"],
            "status": STATUS_SCHEDULED,
            "scheduled_at": {"$gt": now + EDIT_CUTOFF},
        },
        {
            "$set": {"scheduled_at": scheduled_at, "updated_at": now},
            "$inc": {"reschedule_count": 1},
        },
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise _not_editable(campaigns_col.find_one({"_id": campaign["_id"]}) or campaign)
    logger.info("Campaign %s rescheduled to %s by %s", campaign["_id"], scheduled_at, user.get("_id"))
    return updated


def cancel_campaign(campaign_id, user):
    campaign = _load_campaign_for(campaign_id, user)
    if campaign.get("status") != STATUS_SCHEDULED:
        raise _not_editable(campaign)

    lock = campaign_lock(campaign["_id"])
    if not lock.acquire(blocking=True, blocking_timeout=60):
        raise HTTPException(status_code=503, detail="Campaign is still being prepared. Try again in a minute.")
    try:
        now = utc_now()
        updated = campaigns_col.find_one_and_update(
            {
                "_id": campaign["_id"],
                "status": STATUS_SCHEDULED,
                "scheduled_at": {"$gt": now + EDIT_CUTOFF},
            },
            {
                "$set": {
                    "status": STATUS_CANCELLED,
                    "cancelled_at": now,
                    "cancelled_by": user["_id"],
                    "refund_pending": True,
                    "updated_at": now,
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        if not updated:
            raise _not_editable(campaigns_col.find_one({"_id": campaign["_id"]}) or campaign)
        result = messages_col.update_many(
            {"campaign_id": campaign["_id"], "status": STATUS_SCHEDULED},
            {"$set": {"status": STATUS_CANCELLED, "updated_at": now}},
        )
    finally:
        try:
            lock.release()
        except Exception:
            pass

    refunded = settle_cancel_refund(updated["_id"], actor_id=user["_id"])
    logger.info(
        "Campaign %s cancelled by %s: %s messages cancelled, refunded %s",
        campaign["_id"], user.get("_id"), result.modified_count, refunded,
    )
    return campaigns_col.find_one({"_id": campaign["_id"]})


def settle_cancel_refund(campaign_oid, actor_id=None):
    """Refund a cancelled campaign exactly once. Safe to retry from the scheduler."""
    claimed = campaigns_col.find_one_and_update(
        {"_id": campaign_oid, "status": STATUS_CANCELLED, "refund_pending": True},
        {"$set": {"refund_pending": "in_progress"}},
        return_document=ReturnDocument.AFTER,
    )
    if not claimed:
        return 0.0
    # Nothing in a scheduled campaign is sent before release, so the whole charge is refunded.
    amount = float(claimed.get("charged_amount") or 0)
    ok, message = refund_campaign_charge(
        user_id=claimed["user_id"],
        amount=amount,
        campaign_name=claimed.get("campaign_name", ""),
        actor_id=actor_id or claimed.get("cancelled_by") or claimed["user_id"],
        campaign_id=claimed["_id"],
    )
    if not ok:
        campaigns_col.update_one({"_id": campaign_oid}, {"$set": {"refund_pending": True}})
        logger.error("Refund failed for campaign %s: %s", campaign_oid, message)
        return 0.0
    campaigns_col.update_one(
        {"_id": campaign_oid},
        {"$set": {"refund_pending": False, "refunded_amount": amount, "refunded_at": utc_now()}},
    )
    return amount
