"""Fixed-window rate limiting stored in MongoDB (collection rate_limits, expired by a TTL index)."""
from datetime import timedelta

from pymongo import ReturnDocument

from app.security import now


async def hit(db, key: str, limit: int, window_seconds: int) -> bool:
    """Counts one request for `key`. Returns False when the limit for the current window is exceeded."""
    t = now()
    window = int(t.timestamp()) // window_seconds
    doc = await db.rate_limits.find_one_and_update(
        {"_id": f"{key}:{window}"},
        {"$inc": {"count": 1}, "$setOnInsert": {"expires_at": t + timedelta(seconds=window_seconds * 2)}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return doc["count"] <= limit
