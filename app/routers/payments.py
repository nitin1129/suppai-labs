"""Razorpay webhook. Set it up in Razorpay Dashboard → Webhooks with the URL
https://<your-api-host>/payments/razorpay/webhook, the secret in RAZORPAY_WEBHOOK_SECRET, and the events
payment.captured, order.paid, refund.processed and refund.failed.
"""
import json
import logging

from fastapi import APIRouter, Header, HTTPException, Request
from pymongo.errors import DuplicateKeyError

from app.db import get_db
from app.security import now
from app.services import orders as flow
from app.services import razorpay
from app.services.common import new_id, notify

log = logging.getLogger("suppai.labs.payments")
router = APIRouter(prefix="/payments", tags=["Payments"])


@router.post("/razorpay/webhook", include_in_schema=False)
async def razorpay_webhook(
    request: Request,
    x_razorpay_signature: str = Header(""),
    x_razorpay_event_id: str = Header(""),
):
    body = await request.body()
    if not razorpay.verify_webhook_signature(body, x_razorpay_signature):
        raise HTTPException(400, "Bad signature")
    event = json.loads(body)
    db = get_db()

    # Razorpay retries webhooks; handle each event once.
    if x_razorpay_event_id:
        try:
            await db.payment_events.insert_one({"_id": new_id(), "event_id": x_razorpay_event_id,
                                                "event": event.get("event"), "at": now()})
        except DuplicateKeyError:
            return {"ok": True, "duplicate": True}

    kind = event.get("event")
    payload = event.get("payload", {})
    if kind in ("payment.captured", "order.paid"):
        payment = payload.get("payment", {}).get("entity", {})
        rp_order_id = payment.get("order_id") or payload.get("order", {}).get("entity", {}).get("id")
        order = await db.orders.find_one({"payment.razorpay_order_id": rp_order_id}) if rp_order_id else None
        if not order:
            log.warning("webhook %s for unknown Razorpay order %s", kind, rp_order_id)
            return {"ok": True}
        if payment.get("amount") is not None and payment["amount"] != order["amount"] * 100:
            log.error("amount mismatch on %s: got %s", order["reference"], payment.get("amount"))
            return {"ok": True}
        await flow.mark_paid(db, order, payment.get("id"), "webhook")
    elif kind in ("refund.processed", "refund.failed"):
        refund = payload.get("refund", {}).get("entity", {})
        order = await db.orders.find_one({"payment.razorpay_payment_id": refund.get("payment_id")})
        if order:
            new_status = "processed" if kind == "refund.processed" else "failed"
            await db.orders.update_one({"_id": order["_id"]}, {"$set": {"payment.refund_status": new_status,
                                                                        "payment.refund_id": refund.get("id"),
                                                                        "payment.refund_updated_at": now()}})
            if new_status == "processed":
                await notify(db, flow.member_contact(order), "refund_processed", {"reference": order["reference"]})
    return {"ok": True}
