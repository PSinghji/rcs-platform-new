"""One-off: create the MongoDB indexes campaign scheduling relies on.

Run once per environment:  python scripts/create_schedule_indexes.py
On a large messages collection the build takes a while; run it off-peak.
"""
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.database import campaigns_col, messages_col

print(messages_col.create_index([("campaign_id", 1), ("status", 1)], name="campaign_status"))
print(messages_col.create_index([("status", 1)], name="status"))
print(campaigns_col.create_index([("status", 1), ("scheduled_at", 1)], name="status_scheduled_at"))
