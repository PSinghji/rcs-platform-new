"""Releases scheduled campaigns when their send time arrives.

Run it like the other workers:  python workers/campaign_scheduler.py
It is safe to run more than one instance: every release is claimed atomically
and done under the same per-campaign Redis lock the producer uses.
"""
import logging
import os
import sys
import time
from datetime import timedelta

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.database import campaigns_col, messages_col
from app.utils.campaign_schedule_actions import campaign_lock, settle_cancel_refund
from app.utils.scheduling import (
    IST,
    STATUS_CANCELLED,
    STATUS_RELEASING,
    STATUS_SCHEDULED,
    WINDOW_END,
    WINDOW_START,
    utc_now,
)

POLL_SECONDS = int(os.getenv("SCHEDULER_POLL_SECONDS", "30"))
STUCK_RELEASE_AFTER = timedelta(minutes=5)
PUNCH_WARNING_AFTER = timedelta(minutes=15)
REFUND_RETRY_AFTER = timedelta(minutes=2)
LATE_RELEASE_GRACE = timedelta(minutes=15)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [SCHEDULER] %(message)s")
logger = logging.getLogger("CampaignScheduler")


def inside_send_window(now_utc):
    local_time = now_utc.astimezone(IST).time()
    return WINDOW_START <= local_time <= WINDOW_END


def release_campaign(campaign_id, claim_filter):
    """Flip one campaign's scheduled messages to queued. Idempotent."""
    lock = campaign_lock(campaign_id)
    if not lock.acquire(blocking=True, blocking_timeout=60):
        logger.info("Campaign %s busy in producer; will retry next cycle", campaign_id)
        return False
    try:
        now = utc_now()
        claimed = campaigns_col.find_one_and_update(
            {"_id": campaign_id, **claim_filter},
            {"$set": {"status": STATUS_RELEASING, "release_started_at": now, "updated_at": now}},
        )
        if not claimed:
            return False

        result = messages_col.update_many(
            {"campaign_id": campaign_id, "status": STATUS_SCHEDULED},
            {"$set": {"status": "queued", "updated_at": now}},
        )

        punched = int(claimed.get("punched_count", 0))
        total = int(claimed.get("total_numbers", 0))
        # Not fully punched yet: behave like a normal send-now campaign, where
        # the producer flips 'pending' to 'queued' once the last chunk lands.
        next_status = "queued" if punched >= total else "pending"
        if next_status == "pending":
            logger.warning(
                "Campaign %s released before fully punched (%s/%s). Check campaign_producer.",
                campaign_id, punched, total,
            )
        campaigns_col.update_one(
            {"_id": campaign_id, "status": STATUS_RELEASING},
            {"$set": {"status": next_status, "released_at": now, "updated_at": now}},
        )
        logger.info("Released campaign %s: %s messages queued", campaign_id, result.modified_count)
        return True
    finally:
        try:
            lock.release()
        except Exception:
            pass


def run_cycle():
    now = utc_now()

    # 1. Due campaigns. A campaign is released on time even if the poll lands
    # just after 9:00 PM; anything overdue by more than the grace period
    # (scheduler was down) waits for the next 9:00 AM IST.
    due_filter = {"status": STATUS_SCHEDULED, "scheduled_at": {"$lte": now}}
    if not inside_send_window(now):
        due_filter["scheduled_at"]["$gte"] = now - LATE_RELEASE_GRACE
    due = campaigns_col.find(due_filter, {"_id": 1}).sort("scheduled_at", 1).limit(100)
    for campaign in due:
        release_campaign(campaign["_id"], due_filter)

    if not inside_send_window(now):
        overdue = campaigns_col.count_documents(
            {"status": STATUS_SCHEDULED, "scheduled_at": {"$lt": now - LATE_RELEASE_GRACE}}
        )
        if overdue:
            logger.info("%s overdue campaign(s) held until 9:00 AM IST", overdue)

    # 2. Releases interrupted by a crash (messages already partly queued, so
    # finish them regardless of the window).
    stuck_filter = {"status": STATUS_RELEASING, "release_started_at": {"$lt": now - STUCK_RELEASE_AFTER}}
    for campaign in campaigns_col.find(stuck_filter, {"_id": 1}).limit(100):
        logger.warning("Resuming interrupted release of campaign %s", campaign["_id"])
        release_campaign(campaign["_id"], stuck_filter)

    # 3. Refunds for cancellations that crashed before refunding.
    pending_refunds = campaigns_col.find(
        {
            "status": STATUS_CANCELLED,
            "refund_pending": True,
            "cancelled_at": {"$lt": now - REFUND_RETRY_AFTER},
        },
        {"_id": 1},
    ).limit(100)
    for campaign in pending_refunds:
        amount = settle_cancel_refund(campaign["_id"])
        logger.info("Retried refund for cancelled campaign %s: %s", campaign["_id"], amount)

    # 4. Scheduled campaigns whose upload never finished (lost producer chunk).
    incomplete = campaigns_col.find(
        {
            "status": STATUS_SCHEDULED,
            "created_at": {"$lt": now - PUNCH_WARNING_AFTER},
            "punch_warning_at": {"$exists": False},
            "$expr": {"$lt": [{"$ifNull": ["$punched_count", 0]}, "$total_numbers"]},
        },
        {"_id": 1, "punched_count": 1, "total_numbers": 1, "campaign_name": 1},
    ).limit(100)
    for campaign in incomplete:
        logger.error(
            "Scheduled campaign %s (%s) still not fully uploaded: %s/%s",
            campaign["_id"], campaign.get("campaign_name"),
            campaign.get("punched_count", 0), campaign.get("total_numbers"),
        )
        campaigns_col.update_one({"_id": campaign["_id"]}, {"$set": {"punch_warning_at": now}})


def main_loop():
    logger.info("Campaign scheduler started (poll every %ss)", POLL_SECONDS)
    while True:
        try:
            run_cycle()
        except Exception as exc:
            logger.exception("Scheduler cycle failed: %s", exc)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main_loop()
