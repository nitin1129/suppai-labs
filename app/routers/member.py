"""Member side: Diagnose → Lab tests, booking, payment, and Track → Tests.

Member tokens come from the main SuppAI auth (role = member, sub = member id), signed with MEMBER_JWT_SECRET.
Each lab sells its own tests at its own prices (lab_tests). Tests with the same code are compared across labs.
"""
from collections import defaultdict
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.config import get_settings
from app.db import get_db
from app.deps import Principal, current_member, rate_limit
from app.schemas import MEMBER_LABEL, OrderCreate, OrderStatus, PaymentMethod, PaymentVerify
from app.security import local_now, local_today, now
from app.services import orders as flow
from app.services import razorpay
from app.services.common import new_id, next_number
from app.services.storage import get_storage

router = APIRouter(tags=["Member: lab tests"])

MEMBER_CANCEL_BEFORE = {OrderStatus.received, OrderStatus.confirmed}
MAX_DAYS_AHEAD = 60


async def _labs_for_pincode(db, pincode: str, day: date | None) -> list[dict]:
    lab_ids = [a["lab_id"] async for a in db.lab_service_areas.find({"pincode": pincode})]
    if not lab_ids:
        return []
    labs = [l async for l in db.labs.find({"_id": {"$in": lab_ids}, "status": "active"}, {"bank": 0})]
    if day:
        paused = {l["lab_id"] async for l in db.lab_leave.find({"lab_id": {"$in": lab_ids}, "date": day.isoformat()})}
        labs = [l for l in labs if l["_id"] not in paused and _open_on(l, day)]
    return labs


def _open_on(lab: dict, day: date) -> bool:
    return any(h["day"] == day.weekday() for h in lab.get("opening_hours", []))


def _all_slots(lab: dict, day: date) -> list[str]:
    step = timedelta(minutes=get_settings().slot_minutes)
    out = []
    for h in sorted(lab.get("opening_hours", []), key=lambda h: h["opens"]):
        if h["day"] != day.weekday():
            continue
        t = datetime.combine(day, datetime.strptime(h["opens"], "%H:%M").time())
        end = datetime.combine(day, datetime.strptime(h["closes"], "%H:%M").time())
        while t + step <= end:
            if t > local_now():
                out.append(t.strftime("%H:%M"))
            t += step
    return sorted(set(out))


async def _free_slots(db, lab: dict, day: date) -> list[dict]:
    if day < local_today() or day > local_today() + timedelta(days=MAX_DAYS_AHEAD):
        return []
    if await db.lab_leave.find_one({"lab_id": lab["_id"], "date": day.isoformat()}):
        return []
    taken = await flow.booked_counts(db, lab["_id"], day.isoformat())
    cap = flow.slot_capacity(lab)
    return [{"time": t, "available": cap - taken.get(t, 0)} for t in _all_slots(lab, day) if taken.get(t, 0) < cap]


@router.get("/tests")
async def tests_near_me(
    pincode: str = Query(..., pattern=r"^[1-9][0-9]{5}$"),
    day: date | None = Query(None, alias="date", description="Hide labs that are closed or paused on this date"),
    _: Principal = Depends(current_member),
):
    """Tests offered near the member, each with the labs that sell it, cheapest first."""
    db = get_db()
    labs = {l["_id"]: l for l in await _labs_for_pincode(db, pincode, day)}
    if not labs:
        return []
    catalogue = {c["_id"]: c async for c in db.catalog_tests.find({})}
    grouped: dict[str, list[dict]] = defaultdict(list)
    async for t in db.lab_tests.find({"lab_id": {"$in": list(labs)}, "active": True}):
        grouped[t["code"]].append(t)

    out = []
    for code, offers in grouped.items():
        ref = catalogue.get(code) or offers[0]
        out.append({
            "code": code,
            "name": ref["name"],
            "parameters": ref.get("parameters"),
            "fasting": any(o.get("fasting") for o in offers),
            "sample_type": ref.get("sample_type"),
            "labs": sorted(
                [{
                    "lab_id": o["lab_id"], "name": labs[o["lab_id"]]["name"],
                    "nabl_accredited": labs[o["lab_id"]].get("nabl_accredited", False),
                    "test_name": o["name"], "parameters": o.get("parameters"), "fasting": o.get("fasting", False),
                    "price": o["price"], "mrp": o.get("mrp"), "report_hours": o.get("report_hours"),
                    "home_collection": bool(labs[o["lab_id"]].get("home_collection") and o.get("home_collection", True)),
                } for o in offers],
                key=lambda x: (x["price"], x["report_hours"] or 0),
            ),
        })
    return sorted(out, key=lambda x: x["name"])


@router.get("/labs/{lab_id}/slots")
async def slots(lab_id: str, day: date = Query(..., alias="date"), _: Principal = Depends(current_member)):
    db = get_db()
    lab = await db.labs.find_one({"_id": lab_id, "status": "active"})
    if not lab:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Lab not found")
    return {"date": day.isoformat(), "slots": await _free_slots(db, lab, day)}


@router.post("/orders", status_code=status.HTTP_201_CREATED, dependencies=[Depends(rate_limit("book", 30, 3600))])
async def book(body: OrderCreate, member: Principal = Depends(current_member)):
    db, s = get_db(), get_settings()
    lab = await db.labs.find_one({"_id": body.lab_id, "status": "active"})
    if not lab:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Lab not found")
    if not await db.lab_service_areas.find_one({"lab_id": body.lab_id, "pincode": body.pincode}):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "This lab does not cover your pincode")
    test = await db.lab_tests.find_one({"lab_id": body.lab_id, "code": body.test_code, "active": True})
    if not test:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This lab does not offer this test")
    if body.home_collection:
        if not (lab.get("home_collection") and test.get("home_collection", True)):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Home collection is not available for this test at this lab")
        if not body.address:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Address is required for home collection")
        if body.address.pincode != body.pincode:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The collection address must be in the pincode you searched")
    if body.payment_method == PaymentMethod.online and not s.razorpay_enabled:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Online payment is not available yet. Choose cash.")
    if not any(x["time"] == body.slot_time for x in await _free_slots(db, lab, body.slot_date)):
        raise HTTPException(status.HTTP_409_CONFLICT, "This slot is not available")

    day = body.slot_date.isoformat()
    if not await flow.hold_slot(db, lab, day, body.slot_time):
        raise HTTPException(status.HTTP_409_CONFLICT, "This slot just filled up. Pick another time.")

    t = now()
    order = {
        "_id": new_id(),
        "reference": f"SA-TST-{await next_number(db, 'order', start=100000)}",
        "member_id": member.id,
        "lab_id": body.lab_id,
        "lab_name": lab["name"],
        "test": {"code": test["code"], "name": test["name"], "parameters": test.get("parameters"),
                 "fasting": test.get("fasting", False), "sample_type": test.get("sample_type"),
                 "report_hours": test.get("report_hours")},
        "patient": body.patient.model_dump(),
        "contact": {"mobile": body.contact_mobile or body.patient.mobile, "email": body.contact_email},
        "home_collection": body.home_collection,
        "address": body.address.model_dump() if body.address else None,
        "pincode": body.pincode,
        "slot_date": day,
        "slot_time": body.slot_time,
        "amount": test["price"],
        "mrp": test.get("mrp"),
        "payment": {"method": body.payment_method.value, "status": "pending"},
        "status": OrderStatus.received.value,
        "timeline": {OrderStatus.received.value: t},
        "created_at": t,
        "updated_at": t,
    }

    checkout = None
    if body.payment_method == PaymentMethod.online:
        try:
            rp = await razorpay.create_order(order["amount"], order["reference"], {"order_id": order["_id"]})
        except razorpay.RazorpayError:
            await flow.release_slot(db, order)
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Payment service is unavailable. Try again or choose cash.")
        order["payment"]["razorpay_order_id"] = rp["id"]
        checkout = _checkout(order)

    await db.orders.insert_one(order)
    await flow.record_event(db, order, OrderStatus.received, by=f"member:{member.id}")
    if body.payment_method == PaymentMethod.cash:
        await flow.notify_lab_new_order(db, order)  # online orders reach the lab once paid
    out = flow.order_out(order, for_member=True)
    out["checkout"] = checkout
    return out


def _checkout(order: dict) -> dict:
    """What the frontend passes to Razorpay Checkout."""
    s = get_settings()
    return {
        "key": s.razorpay_key_id,
        "order_id": order["payment"]["razorpay_order_id"],
        "amount": order["amount"] * 100,
        "currency": "INR",
        "name": "SuppAI",
        "description": f"{order['test']['name']} · {order['reference']}",
        "prefill": {"name": order["patient"]["name"], "contact": order["contact"]["mobile"],
                    "email": order["contact"].get("email") or ""},
        "pay_within_minutes": s.payment_window_minutes,
    }


async def _my_order(member: Principal, order_id: str) -> dict:
    order = await get_db().orders.find_one({"_id": order_id, "member_id": member.id})
    if not order:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Order not found")
    return order


@router.get("/orders")
async def my_orders(member: Principal = Depends(current_member)):
    cursor = get_db().orders.find({"member_id": member.id}).sort("created_at", -1).limit(200)
    return [flow.order_out(o, for_member=True) async for o in cursor]


@router.get("/orders/{order_id}")
async def track(order_id: str, member: Principal = Depends(current_member)):
    order = await _my_order(member, order_id)
    events = [e async for e in get_db().order_events.find({"order_id": order_id}).sort("at", 1)]
    out = flow.order_out(order, for_member=True)
    out["events"] = [
        {"status": e["status"], "label": MEMBER_LABEL[OrderStatus(e["status"])], "at": e["at"]}
        for e in events if e["status"] in OrderStatus._value2member_map_
    ]
    return out


@router.get("/orders/{order_id}/checkout")
async def checkout(order_id: str, member: Principal = Depends(current_member)):
    """Razorpay Checkout options again, e.g. if the member closed the payment window."""
    order = await _my_order(member, order_id)
    if order["payment"]["method"] != PaymentMethod.online.value or order["payment"]["status"] == "paid":
        raise HTTPException(status.HTTP_409_CONFLICT, "Nothing to pay for this booking")
    if order["status"] == OrderStatus.cancelled.value:
        raise HTTPException(status.HTTP_409_CONFLICT, "This booking was cancelled")
    return _checkout(order)


@router.post("/orders/{order_id}/payment/verify")
async def verify_payment(order_id: str, body: PaymentVerify, member: Principal = Depends(current_member)):
    """Called by the frontend after Razorpay Checkout succeeds. The webhook confirms it as well."""
    order = await _my_order(member, order_id)
    if body.razorpay_order_id != order["payment"].get("razorpay_order_id") or not razorpay.verify_checkout_signature(
        body.razorpay_order_id, body.razorpay_payment_id, body.razorpay_signature
    ):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Payment could not be verified")
    updated = await flow.mark_paid(get_db(), order, body.razorpay_payment_id, "checkout")
    return flow.order_out(updated, for_member=True)


@router.get("/orders/{order_id}/report")
async def report_link(order_id: str, member: Principal = Depends(current_member)):
    order = await _my_order(member, order_id)
    if order["status"] != OrderStatus.result_published.value or not order.get("report_key"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Report is not ready yet")
    await get_db().audit_log.insert_one(
        {"_id": new_id(), "actor": f"member:{member.id}", "action": "report.downloaded", "target": order_id, "at": now()}
    )
    return {"url": get_storage().signed_url(order["report_key"])}


@router.post("/orders/{order_id}/cancel")
async def member_cancel(order_id: str, member: Principal = Depends(current_member)):
    order = await _my_order(member, order_id)
    if OrderStatus(order["status"]) not in MEMBER_CANCEL_BEFORE:
        raise HTTPException(status.HTTP_409_CONFLICT, "This booking can no longer be cancelled online. Contact the lab.")
    updated = await flow.move(get_db(), order, OrderStatus.cancelled, by=f"member:{member.id}", reason="Cancelled by member")
    return flow.order_out(updated, for_member=True)
