"""Campaign scheduling helpers.

Scheduled campaigns are charged and punched immediately, but their messages
are stored with status "scheduled" so rcs_sender (which only reads "queued")
ignores them. workers/campaign_scheduler.py flips them to "queued" when
scheduled_at is reached.

All schedule times are stored in MongoDB as UTC. Portal input is read as IST.
"""
from datetime import datetime, time, timedelta, timezone

import pytz
from bson import ObjectId
from bson.errors import InvalidId

IST = pytz.timezone("Asia/Kolkata")
DEFAULT_SCHEDULE_TIMEZONE = "Asia/Kolkata"

MIN_LEAD = timedelta(minutes=5)
MAX_LEAD = timedelta(days=30)
WINDOW_START = time(9, 0)   # 9:00 AM IST
WINDOW_END = time(21, 0)    # 9:00 PM IST, inclusive

# Campaign statuses used by scheduling.
STATUS_SCHEDULED = "scheduled"
STATUS_RELEASING = "releasing"
STATUS_CANCELLED = "cancelled"

# A reschedule or cancel must happen at least this long before the send time,
# so it cannot race the scheduler's release.
EDIT_CUTOFF = timedelta(minutes=1)


class ScheduleError(ValueError):
    """Raised when a requested schedule time is not acceptable."""


def utc_now():
    return datetime.now(timezone.utc)


def as_utc(value):
    """Return an aware UTC datetime. Naive values are treated as UTC (pymongo default)."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def parse_schedule_time(value, *, naive_is_ist):
    """Parse a requested send time into an aware UTC datetime.

    Accepts a datetime or an ISO 8601 string. Returns None for empty values
    (meaning send now). When naive_is_ist is False, a value without a UTC
    offset is rejected so API callers are never guessed into a timezone.
    """
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            raise ScheduleError(
                "scheduled_at must be an ISO 8601 date-time, for example 2026-12-10T10:00:00+05:30"
            )
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise ScheduleError("scheduled_at must be an ISO 8601 date-time")

    if parsed.tzinfo is None:
        if not naive_is_ist:
            raise ScheduleError(
                "scheduled_at must include a UTC offset, for example 2026-12-10T10:00:00+05:30"
            )
        parsed = IST.localize(parsed)
    return parsed.astimezone(timezone.utc).replace(microsecond=0)


def validate_schedule_time(scheduled_at_utc, now=None):
    """Check lead time and the 9 AM to 9 PM IST sending window."""
    now = as_utc(now) if now else utc_now()
    scheduled_at_utc = as_utc(scheduled_at_utc)

    if scheduled_at_utc < now + MIN_LEAD:
        raise ScheduleError("Schedule time must be at least 5 minutes from now")
    if scheduled_at_utc > now + MAX_LEAD:
        raise ScheduleError("Schedule time can be at most 30 days from now")

    local_time = scheduled_at_utc.astimezone(IST).time()
    if local_time < WINDOW_START or local_time > WINDOW_END:
        raise ScheduleError("Campaigns can only be scheduled between 9:00 AM and 9:00 PM IST")
    return scheduled_at_utc


def resolve_schedule(value, *, naive_is_ist, now=None):
    """Parse and validate in one step. Returns None for send-now."""
    scheduled_at = parse_schedule_time(value, naive_is_ist=naive_is_ist)
    if scheduled_at is None:
        return None
    return validate_schedule_time(scheduled_at, now=now)


def format_ist(value, fmt="%d-%m-%Y %I:%M %p"):
    value = as_utc(value)
    if value is None:
        return "-"
    return value.astimezone(IST).strftime(fmt)


def to_object_id(campaign_id):
    try:
        return ObjectId(campaign_id)
    except (InvalidId, TypeError):
        return None


def user_can_access_campaign(campaign, user):
    """Owner or admin only."""
    if not campaign or not user:
        return False
    if str(user.get("role", "")).lower() == "admin":
        return True
    return str(campaign.get("user_id")) == str(user.get("_id"))
