"""One orders collection feeds both the lab dashboard and the member tracker.

Rules:
- Only forward moves, one stage at a time: received → confirmed → sample_collected → in_lab → result_published.
- Cancel is allowed from any stage before result_published.
- An online order can't be confirmed until it is paid.
- result_published needs a report PDF already uploaded.
- Every move is written to order_events (time + who); tracker dates come from there.
- Every move queues a member notification.
- Cancelling a paid order starts a refund (Razorpay for online, a manual cash refund for cash).
"""
import logging

from fastapi import HTTPException, status
from pymongo.errors import DuplicateKeyError

from app.config import get_settings
from app.schemas import FORWARD_FLOW, MEMBER_LABEL, OrderStatus, PaymentMethod
from app.security import aware, now
from app.services import razorpay
from app.services.common import new_id, notify

log = logging.getLogger("suppai.labs")


# ---------- Slots ----------

def _slot_key(lab_id: str, day: str, time: str) -> str:
    return f"{lab_id}:{day}:{time}"


def slot_capacity(lab: dict) -> int:
    return lab.get("slot_capacity") or get_settings().default_slot_capacity


async def hold_slot(db, lab: dict, day: str, time: str) -> bool:
    """Atomically takes one place in a slot. False when the slot is full."""
    try:
        await db.slot_counts.find_one_and_update(
            {"_id": _slot_key(lab["_id"], day, time), "count": {"$lt": slot_capacity(lab)}},
            {"$inc": {"count": 1}, "$setOnInsert": {"lab_id": lab["_id"], "date": day, "time": time}},
            upsert=True,
        )
    except DuplicateKeyError:  # the slot exists and is full
        return False
    return True


async def release_slot(db, order: dict) -> None:
    await db.slot_counts.update_one(
        {"_id": _slot_key(order["lab_id"], order["slot_date"], order["slot_time"]), "count": {"$gt": 0}},
        {"$inc": {"count": -1}},
    )


async def booked_counts(db, lab_id: str, day: str) -> dict[str, int]:
    return {d["time"]: d["count"] async for d in db.slot_counts.find({"lab_id": lab_id, "date": day})}


# ---------- Status moves ----------

def next_status(current: OrderStatus) -> OrderStatus | None:
    if current not in FORWARD_FLOW:
        return None
    i = FORWARD_FLOW.index(current)
    return FORWARD_FLOW[i + 1] if i + 1 < len(FORWARD_FLOW) else None


def allowed_moves(current: OrderStatus) -> list[OrderStatus]:
    moves = []
    if nxt := next_status(current):
        moves.append(nxt)
    if current in FORWARD_FLOW and current != OrderStatus.result_published:
        moves.append(OrderStatus.cancelled)
    return moves


def member_contact(order: dict) -> dict:
    to = {"member_id": order["member_id"], "mobile": order.get("contact", {}).get("mobile") or order["patient"]["mobile"]}
    if email := order.get("contact", {}).get("email"):
        to["email"] = email
    return to


def _note_data(order: dict, label: str) -> dict:
    return {"reference": order["reference"], "status": label, "test": order["test"]["name"],
            "lab": order.get("lab_name"), "date": order["slot_date"], "time": order["slot_time"],
            "patient": order["patient"]["name"]}


async def record_event(db, order: dict, to: OrderStatus, by: str, extra: dict | None = None) -> None:
    await db.order_events.insert_one(
        {"_id": new_id(), "order_id": order["_id"], "status": to.value, "at": now(), "by": by, **(extra or {})}
    )
    await notify(db, member_contact(order), f"order_{to.value}", _note_data(order, MEMBER_LABEL[to]))


async def notify_lab_new_order(db, order: dict) -> None:
    await notify(db, {"lab_id": order["lab_id"]}, "lab_new_order", _note_data(order, "New booking"))


async def move(db, order: dict, to: OrderStatus, by: str, collector_name: str | None = None, reason: str | None = None) -> dict:
    current = OrderStatus(order["status"])
    if to not in allowed_moves(current):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Cannot move from {current.value} to {to.value}. Allowed: {[m.value for m in allowed_moves(current)] or 'none'}",
        )

    t = now()
    update: dict = {"status": to.value, "updated_at": t, f"timeline.{to.value}": t}
    extra: dict = {}
    pay = order["payment"]

    if to == OrderStatus.confirmed:
        if pay["method"] == PaymentMethod.online.value and pay["status"] != "paid":
            raise HTTPException(status.HTTP_409_CONFLICT, "Waiting for the member's online payment")
    elif to == OrderStatus.sample_collected:
        if not collector_name or not collector_name.strip():
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "collector_name is required")
        update["collected_by"] = collector_name.strip()
        update["collected_at"] = t
        extra["collector_name"] = collector_name.strip()
        if pay["method"] == PaymentMethod.cash.value:
            update["payment.status"] = "paid"
            update["payment.paid_at"] = t
    elif to == OrderStatus.in_lab:
        update["tat_started_at"] = t
    elif to == OrderStatus.result_published:
        if not order.get("report_key"):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Upload the report PDF before publishing")
        started = aware(order.get("tat_started_at"))
        update["tat_hours"] = round((t - started).total_seconds() / 3600, 1) if started else None
    elif to == OrderStatus.cancelled:
        update["cancel_reason"] = reason
        update["cancelled_by"] = by
        extra["reason"] = reason
        if pay["status"] == "paid":
            # Online refunds go through Razorpay; cash is handed back by the lab and marked refunded.
            update["payment.refund_status"] = "pending" if pay["method"] == PaymentMethod.online.value else "manual_pending"

    # Guard on the current status so two clicks can't both move the order.
    result = await db.orders.update_one({"_id": order["_id"], "status": current.value}, {"$set": update})
    if result.modified_count == 0:
        raise HTTPException(status.HTTP_409_CONFLICT, "Order was changed by someone else. Refresh and try again.")
    await record_event(db, order, to, by, extra)
    if to == OrderStatus.cancelled:
        await release_slot(db, order)
    updated = await db.orders.find_one({"_id": order["_id"]})
    if updated["payment"].get("refund_status") == "pending":
        updated = await process_refund(db, updated)
    return updated


# ---------- Payments and refunds ----------

async def mark_paid(db, order: dict, payment_id: str, source: str) -> dict:
    """Idempotent: the checkout callback and the webhook may both arrive."""
    t = now()
    result = await db.orders.update_one(
        {"_id": order["_id"], "payment.status": {"$ne": "paid"}},
        {"$set": {"payment.status": "paid", "payment.paid_at": t, "payment.razorpay_payment_id": payment_id,
                  "payment.confirmed_by": source, "updated_at": t}},
    )
    updated = await db.orders.find_one({"_id": order["_id"]})
    if result.modified_count == 0:
        return updated
    await db.order_events.insert_one(
        {"_id": new_id(), "order_id": order["_id"], "status": "payment_received", "at": t, "by": source}
    )
    if updated["status"] == OrderStatus.cancelled.value:
        # Paid after the order had already been cancelled (e.g. payment window ran out): give the money back.
        await db.orders.update_one({"_id": order["_id"]}, {"$set": {"payment.refund_status": "pending"}})
        return await process_refund(db, await db.orders.find_one({"_id": order["_id"]}))
    await notify(db, member_contact(updated), "payment_received",
                 {**_note_data(updated, "Payment received"), "amount": updated["amount"]})
    await notify_lab_new_order(db, updated)
    return updated


async def process_refund(db, order: dict) -> dict:
    """Starts a Razorpay refund for a paid online order. Safe to call again after a failure."""
    pay = order["payment"]
    if pay.get("refund_status") not in ("pending", "failed") or pay["method"] != PaymentMethod.online.value:
        return order
    payment_id = pay.get("razorpay_payment_id")
    if not payment_id:
        await db.orders.update_one({"_id": order["_id"]}, {"$set": {"payment.refund_status": "failed",
                                                                    "payment.refund_error": "No Razorpay payment id"}})
        return await db.orders.find_one({"_id": order["_id"]})
    try:
        r = await razorpay.refund(payment_id, order["amount"], {"reference": order["reference"]})
        update = {"payment.refund_status": "initiated", "payment.refund_id": r.get("id"),
                  "payment.refund_initiated_at": now()}
        unset = {"payment.refund_error": ""}
        await notify(db, member_contact(order), "refund_initiated", {**_note_data(order, "Refund started"), "amount": order["amount"]})
    except razorpay.RazorpayError as e:
        log.warning("refund failed for %s: %s", order["reference"], e)
        update, unset = {"payment.refund_status": "failed", "payment.refund_error": str(e)[:300]}, {}
    await db.orders.update_one({"_id": order["_id"]}, {"$set": update, **({"$unset": unset} if unset else {})})
    return await db.orders.find_one({"_id": order["_id"]})


# ---------- Output ----------

def order_out(order: dict, for_member: bool = False) -> dict:
    current = OrderStatus(order["status"])
    pay = dict(order["payment"])
    pay.pop("razorpay_payment_id", None) if for_member else None
    out = {
        "id": order["_id"],
        "reference": order["reference"],
        "status": current.value,
        "status_label": MEMBER_LABEL[current],
        "lab_id": order["lab_id"],
        "lab_name": order.get("lab_name"),
        "test": order["test"],
        "patient": order["patient"],
        "home_collection": order["home_collection"],
        "address": order.get("address"),
        "pincode": order["pincode"],
        "slot_date": order["slot_date"],
        "slot_time": order["slot_time"],
        "amount": order["amount"],
        "mrp": order.get("mrp"),
        "payment": pay,
        "timeline": order.get("timeline", {}),
        "has_report": bool(order.get("report_key")),
        "created_at": order["created_at"],
    }
    if not for_member:
        moves = allowed_moves(current)
        if (current == OrderStatus.received and order["payment"]["method"] == PaymentMethod.online.value
                and order["payment"]["status"] != "paid"):
            moves = [m for m in moves if m != OrderStatus.confirmed]
        out["next_actions"] = [m.value for m in moves]
        out["collected_by"] = order.get("collected_by")
        out["contact"] = order.get("contact")
    return out
