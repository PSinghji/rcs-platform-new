import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

for key, value in {
    "JWT_SECRET": "test-secret",
    "JWT_EXPIRE_MINUTES": "60",
    "MONGO_URI": "mongodb://localhost:27017",
    "MONGO_DB": "rcs_test",
    "REDIS_HOST": "localhost",
    "REDIS_PORT": "6379",
}.items():
    os.environ.setdefault(key, value)
os.environ.setdefault("RCS_STATIC_PATH", "/tmp/rcs-platform-test-static")

from bson import ObjectId

from app.utils.scheduling import (
    IST,
    ScheduleError,
    parse_schedule_time,
    resolve_schedule,
    user_can_access_campaign,
    validate_schedule_time,
)

# 2026-12-05 08:00 IST
NOW = IST.localize(datetime(2026, 12, 5, 8, 0)).astimezone(timezone.utc)


def ist(y, mo, d, h, mi):
    return IST.localize(datetime(y, mo, d, h, mi)).astimezone(timezone.utc)


class ParseScheduleTimeTests(unittest.TestCase):
    def test_empty_means_send_now(self):
        self.assertIsNone(parse_schedule_time(None, naive_is_ist=True))
        self.assertIsNone(parse_schedule_time("  ", naive_is_ist=False))

    def test_portal_value_is_read_as_ist(self):
        parsed = parse_schedule_time("2026-12-10T10:00", naive_is_ist=True)
        self.assertEqual(parsed, datetime(2026, 12, 10, 4, 30, tzinfo=timezone.utc))

    def test_api_value_without_offset_is_rejected(self):
        with self.assertRaises(ScheduleError):
            parse_schedule_time("2026-12-10T10:00:00", naive_is_ist=False)

    def test_api_offset_and_z_suffix(self):
        self.assertEqual(
            parse_schedule_time("2026-12-10T10:00:00+05:30", naive_is_ist=False),
            datetime(2026, 12, 10, 4, 30, tzinfo=timezone.utc),
        )
        self.assertEqual(
            parse_schedule_time("2026-12-10T04:30:00Z", naive_is_ist=False),
            datetime(2026, 12, 10, 4, 30, tzinfo=timezone.utc),
        )

    def test_garbage_is_rejected(self):
        with self.assertRaises(ScheduleError):
            parse_schedule_time("tomorrow morning", naive_is_ist=True)


class ValidateScheduleTimeTests(unittest.TestCase):
    def test_window_edges(self):
        validate_schedule_time(ist(2026, 12, 6, 9, 0), now=NOW)
        validate_schedule_time(ist(2026, 12, 6, 21, 0), now=NOW)
        for bad in (ist(2026, 12, 6, 8, 59), ist(2026, 12, 6, 21, 1), ist(2026, 12, 6, 2, 0)):
            with self.assertRaises(ScheduleError):
                validate_schedule_time(bad, now=NOW)

    def test_minimum_lead_time(self):
        now = ist(2026, 12, 5, 12, 0)
        with self.assertRaises(ScheduleError):
            validate_schedule_time(now + timedelta(minutes=4), now=now)
        validate_schedule_time(now + timedelta(minutes=5), now=now)

    def test_maximum_lead_time(self):
        now = ist(2026, 12, 5, 12, 0)
        with self.assertRaises(ScheduleError):
            validate_schedule_time(ist(2027, 1, 4, 12, 1), now=now)
        validate_schedule_time(ist(2027, 1, 4, 12, 0), now=now)

    def test_resolve_combines_parse_and_validate(self):
        self.assertEqual(
            resolve_schedule("2026-12-06T10:00", naive_is_ist=True, now=NOW),
            ist(2026, 12, 6, 10, 0),
        )
        with self.assertRaises(ScheduleError):
            resolve_schedule("2026-12-06T22:00", naive_is_ist=True, now=NOW)


class CampaignAccessTests(unittest.TestCase):
    def test_owner_admin_and_stranger(self):
        owner = {"_id": ObjectId(), "role": "user"}
        campaign = {"user_id": owner["_id"]}
        self.assertTrue(user_can_access_campaign(campaign, owner))
        self.assertTrue(user_can_access_campaign({"user_id": str(owner["_id"])}, owner))
        self.assertTrue(user_can_access_campaign(campaign, {"_id": ObjectId(), "role": "admin"}))
        self.assertFalse(user_can_access_campaign(campaign, {"_id": ObjectId(), "role": "reseller"}))
        self.assertFalse(user_can_access_campaign(None, owner))


class FakeLock:
    def acquire(self, *args, **kwargs):
        return True

    def release(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class ProducerTests(unittest.TestCase):
    def _run(self, campaign_status):
        from workers import campaign_producer

        campaign_id = ObjectId()
        campaigns = MagicMock()
        campaigns.find_one.return_value = {
            "_id": campaign_id, "status": campaign_status, "total_numbers": 2,
            "punched_count": 0, "cutting_threshold": 100, "cutting_target": 0, "cutting_assigned": 0,
        }
        campaigns.find_one_and_update.return_value = {"punched_count": 2, "cutting_assigned": 0}
        messages = MagicMock()
        whitelist = MagicMock()
        whitelist.find.return_value = []
        redis = MagicMock()
        redis.lock.return_value = FakeLock()
        with patch.object(campaign_producer, "campaigns_col", campaigns), \
             patch.object(campaign_producer, "messages_col", messages), \
             patch.object(campaign_producer, "whitelist_col", whitelist), \
             patch.object(campaign_producer, "redis_client", redis):
            campaign_producer.process_job({
                "campaign_id": str(campaign_id),
                "user_id": str(ObjectId()),
                "recipients": [{"mobile": "9876543210"}, {"mobile": "9123456789"}],
            })
        return campaigns, messages

    def test_scheduled_campaign_messages_are_held(self):
        campaigns, messages = self._run("scheduled")
        docs = messages.insert_many.call_args.args[0]
        self.assertEqual({d["status"] for d in docs}, {"scheduled"})
        status_filter = campaigns.update_one.call_args.args[0]["status"]
        self.assertIn("scheduled", status_filter["$nin"])

    def test_send_now_campaign_messages_are_queued(self):
        _, messages = self._run("pending")
        docs = messages.insert_many.call_args.args[0]
        self.assertEqual({d["status"] for d in docs}, {"queued"})

    def test_cancelled_campaign_inserts_nothing(self):
        _, messages = self._run("cancelled")
        messages.insert_many.assert_not_called()


class SchedulerReleaseTests(unittest.TestCase):
    def _release(self, punched, total):
        from workers import campaign_scheduler

        campaign_id = ObjectId()
        campaigns = MagicMock()
        campaigns.find_one_and_update.return_value = {
            "_id": campaign_id, "punched_count": punched, "total_numbers": total,
        }
        messages = MagicMock()
        messages.update_many.return_value.modified_count = punched
        with patch.object(campaign_scheduler, "campaigns_col", campaigns), \
             patch.object(campaign_scheduler, "messages_col", messages), \
             patch.object(campaign_scheduler, "campaign_lock", lambda _id: FakeLock()):
            released = campaign_scheduler.release_campaign(campaign_id, {"status": "scheduled"})
        return released, campaigns, messages

    def test_release_flips_messages_and_campaign(self):
        released, campaigns, messages = self._release(2, 2)
        self.assertTrue(released)
        query, update = messages.update_many.call_args.args
        self.assertEqual(query["status"], "scheduled")
        self.assertEqual(update["$set"]["status"], "queued")
        self.assertEqual(campaigns.update_one.call_args.args[1]["$set"]["status"], "queued")

    def test_partially_uploaded_campaign_released_as_pending(self):
        _, campaigns, _ = self._release(1, 2)
        self.assertEqual(campaigns.update_one.call_args.args[1]["$set"]["status"], "pending")

    def test_window_check(self):
        from workers.campaign_scheduler import inside_send_window

        self.assertTrue(inside_send_window(ist(2026, 12, 6, 9, 0)))
        self.assertFalse(inside_send_window(ist(2026, 12, 6, 21, 30)))


class ApiContractTests(unittest.TestCase):
    def test_create_request_accepts_scheduled_at(self):
        from app.api_v1.campaigns import CampaignCreateRequest

        request = CampaignCreateRequest(
            campaign_name="Scheduled",
            template_id="64f1234567890abcdef12345",
            numbers=["9876543210"],
            scheduled_at="2026-12-10T10:00:00+05:30",
        )
        self.assertEqual(request.scheduled_at, "2026-12-10T10:00:00+05:30")

    def test_new_routes_are_registered(self):
        from app.main import app

        paths = {(route.path, tuple(sorted(route.methods or []))) for route in app.routes if hasattr(route, "methods")}
        self.assertIn(("/api/v1/campaigns/{campaign_id}/schedule", ("PATCH",)), paths)
        self.assertIn(("/api/v1/campaigns/{campaign_id}/cancel", ("POST",)), paths)
        self.assertIn(("/ui/campaigns/{campaign_id}/cancel", ("POST",)), paths)
        self.assertIn(("/ui/campaigns/{campaign_id}/reschedule", ("POST",)), paths)


if __name__ == "__main__":
    unittest.main()
