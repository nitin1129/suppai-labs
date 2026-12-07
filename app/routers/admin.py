"""Admin → Onboarding → Labs."""
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pymongo.errors import DuplicateKeyError

from app.config import get_settings
from app.db import get_db, transaction
from app.deps import Principal, current_admin
from app.schemas import REVIEWABLE_STATUSES, ApplicationStatus, HoldRequest, OrderStatus, PaymentMethod, ReviewAction
from app.security import new_token, now, sha256
from app.services import orders as flow
from app.services.common import audit, new_id, notify, unique_username
from app.services.storage import get_storage

router = APIRouter(prefix="/admin/labs/applications", tags=["Admin: lab onboarding"])


async def _get(app_id: str) -> dict:
    app = await get_db().lab_applications.find_one({"_id": app_id})
    if not app or app["status"] == ApplicationStatus.draft.value:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Application not found")
    return app


@router.get("")
async def list_applications(
    status_: ApplicationStatus | None = Query(None, alias="status"),
    _: Principal = Depends(current_admin),
):
    query = {"status": status_.value} if status_ else {"status": {"$ne": ApplicationStatus.draft.value}}
    cursor = get_db().lab_applications.find(query).sort("submitted_at", -1)
    return [
        {
            "id": a["_id"],
            "reference": a.get("reference"),
            "legal_name": (a.get("centre") or {}).get("legal_name"),
            "city": ((a.get("centre") or {}).get("centre_address") or {}).get("city"),
            "status": a["status"],
            "submitted_at": a.get("submitted_at"),
        }
        async for a in cursor
    ]


@router.get("/{app_id}")
async def get_application(app_id: str, admin: Principal = Depends(current_admin)):
    app = await _get(app_id)
    storage = get_storage()
    out = {k: v for k, v in app.items() if k not in {"draft_token_hash", "_id", "accepting"}}
    out["id"] = app["_id"]
    out["documents"] = [
        {"kind": d["kind"], "filename": d["filename"], "url": storage.signed_url(d["key"])} for d in app.get("documents", [])
    ]
    await audit(get_db(), admin.id, "application.viewed", app_id)
    return out


@router.post("/{app_id}/review")
async def mark_reviewing(app_id: str, admin: Principal = Depends(current_admin)):
    app = await _get(app_id)
    if app["status"] != ApplicationStatus.submitted.value:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Application is {app['status']}")
    await get_db().lab_applications.update_one(
        {"_id": app_id}, {"$set": {"status": ApplicationStatus.under_review.value, "updated_at": now()}}
    )
    await audit(get_db(), admin.id, "application.reviewing", app_id)
    return {"id": app_id, "status": ApplicationStatus.under_review.value}


@router.post("/{app_id}/hold")
async def hold_or_reject(app_id: str, body: HoldRequest, admin: Principal = Depends(current_admin)):
    app = await _get(app_id)
    if ApplicationStatus(app["status"]) not in REVIEWABLE_STATUSES:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Application is {app['status']}")
    new_status = ApplicationStatus.on_hold if body.action == ReviewAction.hold else ApplicationStatus.rejected
    note = {"by": admin.id, "action": body.action.value, "note": body.note, "at": now()}
    await get_db().lab_applications.update_one(
        {"_id": app_id},
        {"$set": {"status": new_status.value, "updated_at": now()}, "$push": {"notes": note}},
    )
    await audit(get_db(), admin.id, f"application.{body.action.value}", app_id, {"note": body.note})
    await notify(
        get_db(),
        {"email": app["centre"]["official_email"]},
        f"lab_application_{body.action.value}",
        {"reference": app.get("reference"), "note": body.note},
    )
    return {"id": app_id, "status": new_status.value}


async def _issue_invite(db, user_id: str, email: str, username: str, session=None) -> None:
    s = get_settings()
    token = new_token()
    await db.lab_users.update_one(
        {"_id": user_id},
        {"$set": {
            "invite_token_hash": sha256(token),
            "invite_expires_at": now() + timedelta(hours=s.invite_expiry_hours),
        }},
        session=session,
    )
    # The link (with the raw token) only ever goes into the outgoing email, never into an API response.
    await notify(db, {"email": email}, "lab_invite", {"username": username, "link": f"{s.invite_link_base}?token={token}"})


@router.post("/{app_id}/accept")
async def accept(app_id: str, admin: Principal = Depends(current_admin)):
    db = get_db()
    app = await _get(app_id)
    if ApplicationStatus(app["status"]) not in REVIEWABLE_STATUSES:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Application is {app['status']}")
    # Claim the application so a double click (or two admins) can't create two labs.
    claimed = await db.lab_applications.update_one(
        {"_id": app_id, "status": {"$in": [s.value for s in REVIEWABLE_STATUSES]}, "accepting": {"$ne": True}},
        {"$set": {"accepting": True}},
    )
    if claimed.modified_count == 0:
        raise HTTPException(status.HTTP_409_CONFLICT, "This application is already being accepted")
    try:
        return await _create_lab(db, app, admin)
    finally:
        await db.lab_applications.update_one({"_id": app_id}, {"$unset": {"accepting": ""}})


async def _create_lab(db, app: dict, admin: Principal) -> dict:
    app_id = app["_id"]
    centre, service = app["centre"], app["service"]
    lab_id, user_id = new_id(), new_id()
    email = centre["official_email"]
    t = now()

    lab = {
        "_id": lab_id,
        "application_id": app_id,
        "reference": app["reference"],
        "name": centre["legal_name"],
        "entity_type": centre["entity_type"],
        "address": centre["centre_address"],
        "contact_phone": centre["contact_phone"],
        "email": email,
        "nabl_accredited": app["regulatory"].get("nabl_accredited", False),
        "home_collection": service["home_collection"],
        "opening_hours": service["opening_hours"],
        "slot_capacity": get_settings().default_slot_capacity,
        "bank": service["bank"],
        "status": "active",
        "created_at": t,
    }
    # The lab starts with the SuppAI catalogue at catalogue prices; it edits them in Tests & prices.
    catalogue = [c async for c in db.catalog_tests.find({"active": True})]
    lab_tests = [
        {"_id": new_id(), "lab_id": lab_id, "code": c["_id"], "name": c["name"], "parameters": c.get("parameters", 1),
         "price": c["price"], "mrp": c.get("mrp"), "fasting": c.get("fasting", False),
         "sample_type": c.get("sample_type", "blood"), "report_hours": c.get("report_hours", 24),
         "home_collection": c.get("home_collection", True), "active": True, "created_at": t, "updated_at": t}
        for c in catalogue
    ]

    for _ in range(3):  # retry if another accept grabs the same username at the same moment
        username = await unique_username(db, centre["legal_name"])
        user = {
            "_id": user_id,
            "lab_id": lab_id,
            "username": username,
            "email": email.lower(),
            "password_hash": None,
            "must_set_password": True,
            "failed_logins": 0,
            "locked_until": None,
            "created_at": t,
        }
        try:
            async with transaction() as session:
                await db.labs.insert_one(lab, session=session)
                await db.lab_users.insert_one(user, session=session)
                if service["pincodes_covered"]:
                    await db.lab_service_areas.insert_many(
                        [{"_id": new_id(), "lab_id": lab_id, "pincode": p} for p in service["pincodes_covered"]],
                        session=session,
                    )
                if lab_tests:
                    await db.lab_tests.insert_many(lab_tests, session=session)
                await db.lab_applications.update_one(
                    {"_id": app_id},
                    {"$set": {"status": ApplicationStatus.active.value, "lab_id": lab_id, "accepted_at": t, "updated_at": t}},
                    session=session,
                )
                await audit(db, admin.id, "application.accepted", app_id, {"lab_id": lab_id, "username": username}, session=session)
            break
        except DuplicateKeyError as e:
            # Without transactions, undo whatever was written before the clash.
            if session_less():
                await _undo_lab(db, lab_id, user_id)
            if "username" not in str(e):
                raise HTTPException(status.HTTP_409_CONFLICT, "A lab already exists for this application")
    else:
        raise HTTPException(status.HTTP_409_CONFLICT, "Could not create a unique username. Try again.")

    await _issue_invite(db, user_id, email, username)
    return {"lab_id": lab_id, "username": username, "email": email, "invite_sent": True}


def session_less() -> bool:
    from app import db as dbmod

    return not get_settings().use_transactions or dbmod._client is None


async def _undo_lab(db, lab_id: str, user_id: str) -> None:
    await db.labs.delete_one({"_id": lab_id})
    await db.lab_users.delete_one({"_id": user_id})
    await db.lab_service_areas.delete_many({"lab_id": lab_id})
    await db.lab_tests.delete_many({"lab_id": lab_id})


@router.post("/{app_id}/resend-invite")
async def resend_invite(app_id: str, admin: Principal = Depends(current_admin)):
    """Replaces 'New password': issues a fresh set-password link and invalidates the old one."""
    db = get_db()
    app = await _get(app_id)
    if app["status"] != ApplicationStatus.active.value:
        raise HTTPException(status.HTTP_409_CONFLICT, "Lab is not active")
    user = await db.lab_users.find_one({"lab_id": app["lab_id"]}, sort=[("created_at", 1)])
    if not user:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Lab login not found")
    await _issue_invite(db, user["_id"], user["email"], user["username"])
    await db.lab_users.update_one({"_id": user["_id"]}, {"$set": {"failed_logins": 0, "locked_until": None}})
    await audit(db, admin.id, "lab.invite_resent", app_id, {"user_id": user["_id"]})
    return {"username": user["username"], "email": user["email"], "invite_sent": True}


# ---------- Labs and orders (admin) ----------

orders_router = APIRouter(prefix="/admin", tags=["Admin: labs and orders"])


@orders_router.get("/labs")
async def list_labs(_: Principal = Depends(current_admin)):
    return [
        {"id": l["_id"], "name": l["name"], "reference": l.get("reference"), "status": l["status"],
         "city": (l.get("address") or {}).get("city"), "created_at": l.get("created_at")}
        async for l in get_db().labs.find({}, {"bank": 0}).sort("created_at", -1)
    ]


@orders_router.post("/labs/{lab_id}/suspend")
async def suspend_lab(lab_id: str, admin: Principal = Depends(current_admin)):
    return await _set_lab_status(lab_id, "suspended", admin)


@orders_router.post("/labs/{lab_id}/activate")
async def activate_lab(lab_id: str, admin: Principal = Depends(current_admin)):
    return await _set_lab_status(lab_id, "active", admin)


async def _set_lab_status(lab_id: str, new_status: str, admin: Principal) -> dict:
    r = await get_db().labs.update_one({"_id": lab_id}, {"$set": {"status": new_status, "updated_at": now()}})
    if r.matched_count == 0:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Lab not found")
    await audit(get_db(), admin.id, f"lab.{new_status}", lab_id)
    return {"id": lab_id, "status": new_status}


@orders_router.get("/orders")
async def list_orders(
    refund_status: str | None = Query(None, description="pending, initiated, failed, manual_pending, processed"),
    status_: OrderStatus | None = Query(None, alias="status"),
    _: Principal = Depends(current_admin),
):
    query: dict = {}
    if refund_status:
        query["payment.refund_status"] = refund_status
    if status_:
        query["status"] = status_.value
    cursor = get_db().orders.find(query).sort("created_at", -1).limit(500)
    return [flow.order_out(o) async for o in cursor]


@orders_router.post("/orders/{order_id}/refund")
async def retry_refund(order_id: str, admin: Principal = Depends(current_admin)):
    """Retries a failed online refund through Razorpay."""
    db = get_db()
    order = await db.orders.find_one({"_id": order_id})
    if not order:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Order not found")
    pay = order["payment"]
    if pay["method"] != PaymentMethod.online.value or pay.get("refund_status") not in ("pending", "failed"):
        raise HTTPException(status.HTTP_409_CONFLICT, f"No online refund to retry (refund status: {pay.get('refund_status')})")
    updated = await flow.process_refund(db, order)
    await audit(db, admin.id, "order.refund_retried", order_id, {"result": updated["payment"].get("refund_status")})
    return flow.order_out(updated)
