import csv
import hashlib
import io
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from io import StringIO
from typing import Any

from bson import ObjectId
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Path, Query, UploadFile
from fastapi.responses import StreamingResponse
from openpyxl import load_workbook
from pydantic import BaseModel, ConfigDict, Field
from pymongo.errors import DuplicateKeyError

from app.api_v1.dependencies import get_api_user, get_owned_campaign
from app.database import campaigns_col, db, messages_col, templates_col
from app.modules.campaigns.routes import create_campaign as create_campaign_ui
from app.utils.campaign_schedule_actions import cancel_campaign, reschedule_campaign
from app.utils.scheduling import ScheduleError, resolve_schedule
from app.utils.template_variables import normalize_variable_name


router = APIRouter(prefix="/campaigns", tags=["API Campaigns"])
api_requests_col = db.api_requests
MAX_JSON_NUMBERS = 100000
MAX_UPLOAD_NUMBERS = 500000
MAX_UPLOAD_BYTES = 20 * 1024 * 1024


class CampaignRecipient(BaseModel):
    mobile: str = Field(description="Indian mobile number, with or without the +91 country code")
    variables: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Template variable values for this recipient. Keys must match placeholders in the approved "
            "template, for example name for {{name}} and coupon_code for {{coupon_code}}."
        ),
    )


class CampaignCreateRequest(BaseModel):
    campaign_name: str = Field(description="Unique campaign display name")
    template_id: str = Field(description="Approved template ID returned by GET /api/v1/templates/approved")
    numbers: list[str] = Field(
        default_factory=list,
        description="Legacy/simple campaign mobile-number list. Existing integrations can continue using this field.",
    )
    recipients: list[CampaignRecipient] = Field(
        default_factory=list,
        description=(
            "Recipients with per-recipient variable values. Use this for dynamic campaigns without uploading a file. "
            "When recipients is supplied, it takes precedence over numbers."
        ),
    )
    scheduled_at: str | None = Field(
        default=None,
        description=(
            "Optional one-time send time, ISO 8601 with a UTC offset, for example 2026-12-10T10:00:00+05:30. "
            "Must be 5 minutes to 30 days ahead and between 9:00 AM and 9:00 PM IST. Omit to send now."
        ),
    )

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "campaign_name": "Simple November Campaign",
                    "template_id": "64f1234567890abcdef12345",
                    "numbers": ["9876543210", "+919123456789"],
                },
                {
                    "campaign_name": "Scheduled December Campaign",
                    "template_id": "64f1234567890abcdef12345",
                    "numbers": ["9876543210"],
                    "scheduled_at": "2026-12-10T10:00:00+05:30",
                },
                {
                    "campaign_name": "Personalized November Campaign",
                    "template_id": "64f1234567890abcdef12345",
                    "recipients": [
                        {
                            "mobile": "9876543210",
                            "variables": {"name": "Asha", "coupon_code": "SAVE20"},
                        },
                        {
                            "mobile": "+919123456789",
                            "variables": {"name": "Ravi", "coupon_code": "SAVE10"},
                        },
                    ],
                },
            ]
        }
    )


class CampaignScheduleRequest(BaseModel):
    scheduled_at: str = Field(
        description="New send time, ISO 8601 with a UTC offset, for example 2026-12-10T15:30:00+05:30"
    )


def _iso(value):
    if not value:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _serialize_campaign(campaign: dict):
    return {
        "id": str(campaign["_id"]),
        "campaign_name": campaign.get("campaign_name", ""),
        "template_id": str(campaign.get("template_id", "")),
        "template_name": campaign.get("template_name", ""),
        "status": campaign.get("status", "queued"),
        "total_numbers": int(campaign.get("total_numbers", 0)),
        "queued_count": int(campaign.get("queued_count", 0)),
        "sent_count": int(campaign.get("sent_count", 0)),
        "delivered_count": int(campaign.get("delivered_count", 0)),
        "read_count": int(campaign.get("read_count", 0)),
        "clicked_count": int(campaign.get("clicked_count", 0)),
        "replied_count": int(campaign.get("replied_count", 0)),
        "failed_count": int(campaign.get("failed_count", 0)),
        "message_mode": campaign.get("message_mode", "simple"),
        "template_variables": campaign.get("template_variables", []),
        "created_at": campaign.get("created_at"),
        "completed_at": campaign.get("completed_at"),
        "scheduled_at": _iso(campaign.get("scheduled_at")),
        "cancelled_at": _iso(campaign.get("cancelled_at")),
        "refunded_amount": campaign.get("refunded_amount"),
    }


def _normalize_numbers(values):
    result = []
    seen = set()
    for value in values:
        number = re.sub(r"\D", "", str(value or ""))
        if len(number) == 12 and number.startswith("91"):
            number = number[2:]
        if re.fullmatch(r"[6-9]\d{9}", number) and number not in seen:
            seen.add(number)
            result.append(number)
    return result


def _read_uploaded_recipients(filename: str, content: bytes):
    suffix = (filename or "").lower().rsplit(".", 1)[-1]
    if suffix == "xlsx":
        try:
            workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            worksheet = workbook.worksheets[0]
            rows = worksheet.iter_rows(values_only=True)
            header = next(rows, None)
            if not header:
                raise HTTPException(status_code=400, detail="Excel file is empty")
            normalized_headers = [normalize_variable_name(value) for value in header]
            if "mobile" not in normalized_headers:
                raise HTTPException(status_code=400, detail='Excel file must contain a "Mobile" column in the first row')
            recipients = []
            for row in rows:
                record = {normalized_headers[i]: row[i] for i in range(min(len(row), len(normalized_headers)))}
                recipients.append({
                    "mobile": record.pop("mobile", ""),
                    "variables": record,
                })
            return recipients
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid XLSX file")

    if suffix not in {"csv", "txt"}:
        raise HTTPException(status_code=400, detail="Number file must be CSV, TXT, or XLSX")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="CSV or TXT file must use UTF-8 encoding")
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        return []
    normalized_headers = [normalize_variable_name(value) for value in rows[0]]
    if "mobile" in normalized_headers:
        recipients = []
        for row in rows[1:]:
            record = {normalized_headers[i]: row[i] for i in range(min(len(row), len(normalized_headers)))}
            recipients.append({"mobile": record.pop("mobile", ""), "variables": record})
        return recipients
    # Backward compatibility for headerless one-column number files.
    return [{"mobile": value, "variables": {}} for row in rows for value in row]


def _validate_template(template_id: str):
    try:
        template = templates_col.find_one({"_id": ObjectId(template_id), "status": "approved"})
    except Exception:
        template = None
    if not template:
        raise HTTPException(status_code=400, detail="Approved template not found")
    return template


def _idempotency_fingerprint(campaign_name: str, template_id: str, numbers: list[str], scheduled_at: str = ""):
    digest = hashlib.sha256()
    digest.update(campaign_name.strip().encode())
    digest.update(template_id.encode())
    if scheduled_at:
        # Only mixed in when present, so send-now fingerprints are unchanged.
        digest.update(b"scheduled_at:" + scheduled_at.encode())
    for number in numbers:
        digest.update(number.encode())
        digest.update(b"\n")
    return digest.hexdigest()


def _reserve_request(user: dict, key: str, fingerprint: str):
    if not 8 <= len(key) <= 128:
        raise HTTPException(status_code=400, detail="Idempotency-Key must contain 8 to 128 characters")
    api_requests_col.create_index([("user_id", 1), ("key", 1)], unique=True)
    document = {
        "user_id": user["_id"],
        "key": key,
        "fingerprint": fingerprint,
        "status": "processing",
        "created_at": datetime.now(timezone.utc),
    }
    try:
        api_requests_col.insert_one(document)
        return None
    except DuplicateKeyError:
        existing = api_requests_col.find_one({"user_id": user["_id"], "key": key})
        if existing.get("fingerprint") != fingerprint:
            raise HTTPException(status_code=409, detail="Idempotency-Key was already used for a different request")
        if existing.get("status") == "completed":
            return existing.get("response")
        raise HTTPException(status_code=409, detail="An identical campaign request is already processing")


async def _create_campaign(
    campaign_name: str,
    template_id: str,
    recipients: list[dict],
    idempotency_key: str | None,
    user: dict,
    scheduled_at: str | None = None,
):
    try:
        scheduled_at_utc = resolve_schedule(scheduled_at, naive_is_ist=False)
    except ScheduleError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    scheduled_at_iso = scheduled_at_utc.isoformat() if scheduled_at_utc else ""

    campaign_name = campaign_name.strip()
    if not campaign_name:
        raise HTTPException(status_code=400, detail="Campaign name is required")
    _validate_template(template_id)
    normalized_recipients = []
    seen = set()
    for recipient in recipients:
        mobile_values = _normalize_numbers([recipient.get("mobile")])
        if not mobile_values or mobile_values[0] in seen:
            continue
        seen.add(mobile_values[0])
        normalized_recipients.append({
            "mobile": mobile_values[0],
            "variables": recipient.get("variables", {}),
        })
    if not normalized_recipients:
        raise HTTPException(status_code=400, detail="No valid mobile numbers were supplied")

    # API consumers may provide a stable key when they want safe retry semantics.
    # For normal interactive use, generate one so callers are not forced to do it.
    idempotency_key = (idempotency_key or "").strip() or str(uuid.uuid4())

    fingerprint = _idempotency_fingerprint(
        campaign_name, template_id,
        [json.dumps(item, sort_keys=True, default=str) for item in normalized_recipients],
        scheduled_at_iso,
    )
    previous_response = _reserve_request(user, idempotency_key, fingerprint)
    if previous_response:
        return previous_response

    try:
        response = await create_campaign_ui(
            {
                "campaign_name": campaign_name,
                "template_id": template_id,
                "recipients": normalized_recipients,
                "scheduled_at": scheduled_at_iso or None,
            },
            current_user=user,
        )
        if isinstance(response, dict):
            response["idempotency_key"] = idempotency_key
        api_requests_col.update_one(
            {"user_id": user["_id"], "key": idempotency_key},
            {"$set": {"status": "completed", "response": response, "completed_at": datetime.now(timezone.utc)}},
        )
        return response
    except Exception:
        api_requests_col.delete_one({"user_id": user["_id"], "key": idempotency_key, "status": "processing"})
        raise


@router.post(
    "",
    status_code=202,
    summary="Create Simple or Dynamic Campaign From JSON",
    description=(
        "Create a campaign without a CSV/XLSX upload. Existing simple integrations may send numbers. "
        "Dynamic integrations send recipients, where each item contains a mobile number and a variables object. "
        "Every variable key must match a {{placeholder}} in the approved template. The optional Idempotency-Key "
        "header makes retries safe; the server generates one when omitted."
    ),
    responses={
        202: {"description": "Campaign accepted for background processing"},
        400: {"description": "Invalid recipient, template, provider, or missing dynamic value"},
        401: {"description": "Bearer token missing, invalid, or expired"},
        402: {"description": "Insufficient wallet balance"},
        409: {"description": "Campaign name or idempotency-key conflict"},
        413: {"description": "JSON recipient limit exceeded"},
    },
)
async def create_campaign_json(
    data: CampaignCreateRequest,
    idempotency_key: str | None = Header(
        default=None,
        alias="Idempotency-Key",
        description="Optional retry key. A UUID is generated automatically when omitted.",
    ),
    user=Depends(get_api_user),
):
    raw_recipients = [recipient.model_dump() for recipient in data.recipients] or [
        {"mobile": number, "variables": {}} for number in data.numbers
    ]
    if len(raw_recipients) > MAX_JSON_NUMBERS:
        raise HTTPException(
            status_code=413,
            detail=f"JSON requests support at most {MAX_JSON_NUMBERS} numbers; use /campaigns/upload",
        )
    return await _create_campaign(
        data.campaign_name, data.template_id, raw_recipients, idempotency_key, user, data.scheduled_at
    )


@router.post(
    "/upload",
    status_code=202,
    summary="Create Campaign From File",
    description=(
        "Upload CSV, TXT, or XLSX mobile numbers. For XLSX, the first worksheet must contain a Mobile column. "
        "The server generates an idempotency key automatically when the optional header is omitted."
    ),
    responses={
        202: {
            "description": "Campaign accepted",
            "content": {"application/json": {"example": {
                "status": "success",
                "message": "Campaign accepted. Processing in background.",
                "campaign_id": "64f1234567890abcdef12345",
                "idempotency_key": "7d031802-58cb-4ed3-a047-6a850ab4354e",
            }}},
        },
        400: {"description": "Invalid template or number file"},
        401: {"description": "Bearer token missing, invalid, or expired"},
        402: {"description": "Insufficient wallet balance"},
        413: {"description": "File or unique-number limit exceeded"},
    },
)
async def create_campaign_upload(
    campaign_name: str = Form(..., description="Unique campaign display name"),
    template_id: str = Form(..., description="Approved template id returned by GET /api/v1/templates/approved"),
    scheduled_at: str | None = Form(
        default=None,
        description="Optional send time, ISO 8601 with a UTC offset, e.g. 2026-12-10T10:00:00+05:30. Omit to send now.",
    ),
    numbers_file: UploadFile = File(
        ...,
        description='CSV/TXT file containing numbers, or XLSX file with a "Mobile" column in the first worksheet.',
    ),
    idempotency_key: str | None = Header(
        default=None,
        alias="Idempotency-Key",
        description="Optional retry key. A UUID is generated automatically when omitted.",
    ),
    user=Depends(get_api_user),
):
    content = await numbers_file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Number file exceeds the 20 MB limit")
    recipients = _read_uploaded_recipients(numbers_file.filename or "", content)
    if len(recipients) > MAX_UPLOAD_NUMBERS:
        raise HTTPException(status_code=413, detail=f"A campaign supports at most {MAX_UPLOAD_NUMBERS} unique numbers")
    return await _create_campaign(campaign_name, template_id, recipients, idempotency_key, user, scheduled_at)


@router.get("", include_in_schema=False)
def list_campaigns(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    status: str = Query(default=None),
    user=Depends(get_api_user),
):
    ownership = {
        "$or": [
            {"user_id": user["_id"]},
            {"user_id": str(user["_id"])},
        ]
    }
    query = {"$and": [ownership, {"status": status}]} if status else ownership
    cursor = campaigns_col.find(query).sort("created_at", -1).skip(offset).limit(limit)
    return {
        "items": [_serialize_campaign(item) for item in cursor],
        "limit": limit,
        "offset": offset,
        "total": campaigns_col.count_documents(query),
    }


@router.get("/{campaign_id}", include_in_schema=False)
def get_campaign(campaign_id: str, user=Depends(get_api_user)):
    return _serialize_campaign(get_owned_campaign(campaign_id, user))


@router.get(
    "/{campaign_id}/status",
    summary="Get Campaign Status",
    description="Return the current processing and delivery totals for an authorized campaign.",
)
def get_campaign_status(
    campaign_id: str = Path(..., description="Campaign id returned by either campaign-creation endpoint"),
    user=Depends(get_api_user),
):
    campaign = get_owned_campaign(campaign_id, user)
    return _serialize_campaign(campaign)


@router.patch(
    "/{campaign_id}/schedule",
    summary="Reschedule Campaign",
    description=(
        "Change the send time of a scheduled campaign that has not started. Allowed until 1 minute before "
        "the current send time. The new time follows the same rules as creation."
    ),
    responses={
        400: {"description": "Invalid or out-of-window time"},
        404: {"description": "Campaign not found"},
        409: {"description": "Campaign is not scheduled, already started, or too close to its send time"},
    },
)
def reschedule_campaign_api(
    data: CampaignScheduleRequest,
    campaign_id: str = Path(..., description="Campaign id"),
    user=Depends(get_api_user),
):
    return _serialize_campaign(reschedule_campaign(campaign_id, data.scheduled_at, user, naive_is_ist=False))


@router.post(
    "/{campaign_id}/cancel",
    summary="Cancel Scheduled Campaign",
    description=(
        "Cancel a scheduled campaign that has not started. The full campaign charge is refunded to the wallet."
    ),
    responses={
        404: {"description": "Campaign not found"},
        409: {"description": "Campaign is not scheduled, already started, or too close to its send time"},
        503: {"description": "Campaign upload still in progress; retry shortly"},
    },
)
def cancel_campaign_api(
    campaign_id: str = Path(..., description="Campaign id"),
    user=Depends(get_api_user),
):
    return _serialize_campaign(cancel_campaign(campaign_id, user))


@router.get(
    "/{campaign_id}/report",
    summary="Download Campaign Report",
    description="Download the campaign report as CSV. The Bearer token is required.",
    responses={200: {"description": "CSV report file"}},
)
def download_campaign_report(
    campaign_id: str = Path(..., description="Campaign id returned by either campaign-creation endpoint"),
    status: str = Query(default=None, description="Optional message status filter, for example delivered, failed, or read"),
    user=Depends(get_api_user),
):
    campaign = get_owned_campaign(campaign_id, user)
    query = {"campaign_id": campaign["_id"]}
    if status:
        query["status"] = status
    template_name = campaign.get("template_name") or "-"

    def generate_csv():
        output = StringIO()
        writer = csv.writer(output)
        writer.writerow(["Mobile", "Status", "Template Name", "Sent Time (IST)"])
        projection = {
            "_id": 0,
            "mobile": 1,
            "status": 1,
            "updated_at": 1,
            "created_at": 1,
        }
        cursor = messages_col.find(query, projection=projection).batch_size(5000)
        for message in cursor:
            raw_time = message.get("updated_at") or message.get("created_at")
            if raw_time and isinstance(raw_time, datetime):
                formatted_time = (raw_time + timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
            else:
                formatted_time = "-"
            writer.writerow([
                message.get("mobile"),
                str(message.get("status", "pending")).upper(),
                template_name,
                formatted_time,
            ])
            if output.tell() >= 256 * 1024:
                yield output.getvalue()
                output.seek(0)
                output.truncate(0)
        if output.tell():
            yield output.getvalue()

    return StreamingResponse(
        generate_csv(),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=RCS_Report_{campaign_id}.csv"},
    )
