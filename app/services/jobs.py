"""Background jobs run inside the app process (started from main.lifespan):

- send queued notifications (every NOTIFY_POLL_SECONDS)
- cancel online orders not paid within PAYMENT_WINDOW_MINUTES, freeing the slot (every minute)
- delete draft applications untouched for DRAFT_RETENTION_DAYS, with their files (every hour)

All jobs are safe to run in several workers at once.
"""
import asyncio
import logging
from datetime import timedelta

from fastapi import HTTPException

from app.config import get_settings
from app.schemas import ApplicationStatus, OrderStatus, PaymentMethod
from app.security import now
from app.services import notifier
from app.services import orders as flow
from app.services.storage import get_storage

log = logging.getLogger("suppai.labs.jobs")


async def expire_unpaid_orders(db) -> int:
    cutoff = now() - timedelta(minutes=get_settings().payment_window_minutes)
    n = 0
    cursor = db.orders.find({
        "status": OrderStatus.received.value,
        "payment.method": PaymentMethod.online.value,
        "payment.status": {"$ne": "paid"},
        "created_at": {"$lt": cutoff},
    })
    async for order in cursor:
        try:
            await flow.move(db, order, OrderStatus.cancelled, by="system", reason="Payment not completed in time")
            n += 1
        except HTTPException:
            pass  # moved by someone else meanwhile
    return n


async def delete_stale_drafts(db) -> int:
    cutoff = now() - timedelta(days=get_settings().draft_retention_days)
    storage = get_storage()
    n = 0
    async for app in db.lab_applications.find({"status": ApplicationStatus.draft.value, "updated_at": {"$lt": cutoff}}):
        for d in app.get("documents", []):
            await storage.delete(d["key"])
        await db.lab_applications.delete_one({"_id": app["_id"], "status": ApplicationStatus.draft.value})
        n += 1
    return n


async def run_forever(db) -> None:
    s = get_settings()
    last_minute = last_hour = 0.0
    loop = asyncio.get_running_loop()
    while True:
        try:
            if s.notifications_enabled:
                await notifier.process_batch(db)
            t = loop.time()
            if t - last_minute >= 60:
                last_minute = t
                await expire_unpaid_orders(db)
            if t - last_hour >= 3600:
                last_hour = t
                await delete_stale_drafts(db)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — keep the loop alive
            log.exception("background job failed")
        await asyncio.sleep(s.notify_poll_seconds)
