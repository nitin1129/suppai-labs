"""Tests & prices, settings, calendar, slot capacity, payments, refunds, notifications, background jobs and security fixes."""
import copy
import hashlib
import hmac
import json
from datetime import timedelta

import jwt
import pytest

from app.config import Settings, get_settings
from app.security import create_access_token, local_today, now
from app.services import jobs, notifier, razorpay
from app.services import storage as storagemod
from tests.test_flow import ADDRESS, APPLICATION, PDF, bearer, member_token
from tests.test_flow import client  # noqa: F401  (fixture)

TOMORROW = lambda n=1: (local_today() + timedelta(days=n)).isoformat()  # noqa: E731


async def admin_token(client) -> str:
    r = await client.post("/auth/admin/login", json={"username": "admin@suppai.in", "password": "adminpass123"})
    return r.json()["access_token"]


async def make_lab(client, name="Apex Diagnostics Pvt Ltd", email="ops@apexdiagnostics.in", pincodes=("834001", "834002")) -> tuple[str, str]:
    """Applies, gets accepted and signs in. Returns (lab_id, lab_token)."""
    data = copy.deepcopy(APPLICATION)
    data["centre"]["legal_name"], data["centre"]["official_email"] = name, email
    data["service"]["pincodes_covered"] = list(pincodes)
    r = await client.post("/labs/applications", json=data)
    app_id, h = r.json()["id"], {"X-Draft-Token": r.json()["draft_token"]}
    for kind in ("clinical_registration", "pan_card", "cancelled_cheque"):
        await client.post(f"/labs/applications/{app_id}/documents", data={"kind": kind},
                          files={"file": (f"{kind}.pdf", PDF, "application/pdf")}, headers=h)
    assert (await client.post(f"/labs/applications/{app_id}/submit", headers=h)).status_code == 200
    admin = await admin_token(client)
    r = await client.post(f"/admin/labs/applications/{app_id}/accept", headers=bearer(admin))
    assert r.status_code == 200, r.text
    username = r.json()["username"]
    invite = await client.db.notifications.find_one({"template": "lab_invite", "data.username": username})
    token = invite["data"]["link"].split("token=")[1]
    r = await client.post("/auth/lab/set-password", json={"token": token, "password": "LabPassword2026"})
    lab_token = r.json()["access_token"]
    lab_id = (await client.get("/lab/me", headers=bearer(lab_token))).json()["lab"]["id"]
    return lab_id, lab_token


def order_body(lab_id, **kw):
    body = {
        "lab_id": lab_id, "test_code": "THY-3", "pincode": "834001", "home_collection": False,
        "patient": {"name": "Sita Devi", "age": 52, "gender": "F", "mobile": "9123456780"},
        "slot_date": TOMORROW(), "slot_time": "09:00", "payment_method": "cash",
    }
    body.update(kw)
    return body


# ---------- Tests & prices ----------

async def test_lab_tests_and_price_comparison(client):
    lab_a, tok_a = await make_lab(client)
    lab_b, tok_b = await make_lab(client, "Bright Path Labs", "hello@brightpath.in")
    member = bearer(member_token("m1"))

    # Accepted labs start with the catalogue.
    tests_a = (await client.get("/lab/tests", headers=bearer(tok_a))).json()
    assert [t["code"] for t in tests_a] == ["THY-3"]

    # Lab B undercuts on price.
    tid_b = (await client.get("/lab/tests", headers=bearer(tok_b))).json()[0]["id"]
    assert (await client.patch(f"/lab/tests/{tid_b}", json={"price": 299}, headers=bearer(tok_b))).status_code == 200
    assert (await client.patch(f"/lab/tests/{tid_b}", json={"price": 999}, headers=bearer(tok_b))).status_code == 422  # above MRP
    # Lab A adds its own test.
    new = {"code": "vitd", "name": "Vitamin D", "parameters": 1, "price": 799, "mrp": 1200,
           "fasting": False, "sample_type": "blood", "report_hours": 24}
    r = await client.post("/lab/tests", json=new, headers=bearer(tok_a))
    assert r.status_code == 201 and r.json()["code"] == "VITD"
    assert (await client.post("/lab/tests", json=new, headers=bearer(tok_a))).status_code == 409
    # Lab B can't edit lab A's test.
    assert (await client.patch(f"/lab/tests/{r.json()['id']}", json={"price": 1}, headers=bearer(tok_b))).status_code == 404

    catalogue = {t["code"]: t for t in (await client.get("/tests?pincode=834001", headers=member)).json()}
    assert [l["lab_id"] for l in catalogue["THY-3"]["labs"]] == [lab_b, lab_a]  # cheapest first
    assert catalogue["THY-3"]["labs"][0]["price"] == 299
    assert [l["lab_id"] for l in catalogue["VITD"]["labs"]] == [lab_a]

    # Booking charges the lab's own price.
    r = await client.post("/orders", json=order_body(lab_b), headers=member)
    assert r.status_code == 201 and r.json()["amount"] == 299

    # Switching a test off hides it and blocks booking it.
    await client.patch(f"/lab/tests/{tid_b}", json={"active": False}, headers=bearer(tok_b))
    catalogue = {t["code"]: t for t in (await client.get("/tests?pincode=834001", headers=member)).json()}
    assert [l["lab_id"] for l in catalogue["THY-3"]["labs"]] == [lab_a]
    assert (await client.post("/orders", json=order_body(lab_b, slot_time="10:00"), headers=member)).status_code == 404


async def test_service_settings_and_paused_filter(client):
    lab_id, tok = await make_lab(client)
    member = bearer(member_token("m1"))
    h = bearer(tok)

    assert (await client.put("/lab/service-areas", json={"pincodes": ["834009", "834009", "834001"]}, headers=h)).json() == {
        "pincodes_covered": ["834001", "834009"]}
    assert (await client.get("/tests?pincode=834002", headers=member)).json() == []
    assert (await client.get("/tests?pincode=834009", headers=member)).json() != []
    assert (await client.put("/lab/service-areas", json={"pincodes": ["12345"]}, headers=h)).status_code == 422

    # Open only on the weekday of the day after tomorrow.
    day = local_today() + timedelta(days=2)
    hours = {"opening_hours": [{"day": day.weekday(), "opens": "08:00", "closes": "10:00"}]}
    assert (await client.put("/lab/opening-hours", json=hours, headers=h)).status_code == 200
    bad = {"opening_hours": [{"day": 0, "opens": "10:00", "closes": "08:00"}]}
    assert (await client.put("/lab/opening-hours", json=bad, headers=h)).status_code == 422
    slots = (await client.get(f"/labs/{lab_id}/slots?date={day.isoformat()}", headers=member)).json()["slots"]
    assert [s["time"] for s in slots] == ["08:00", "08:30", "09:00", "09:30"]
    assert (await client.get(f"/labs/{lab_id}/slots?date={TOMORROW()}", headers=member)).json()["slots"] == []

    # /tests?date= hides labs that are closed or paused that day.
    assert (await client.get(f"/tests?pincode=834001&date={day.isoformat()}", headers=member)).json() != []
    assert (await client.get(f"/tests?pincode=834001&date={TOMORROW()}", headers=member)).json() == []
    await client.post("/lab/leave", json={"date": day.isoformat()}, headers=h)
    assert (await client.get(f"/tests?pincode=834001&date={day.isoformat()}", headers=member)).json() == []

    r = await client.patch("/lab/settings", json={"slot_capacity": 2, "home_collection": False}, headers=h)
    assert r.json()["slot_capacity"] == 2 and r.json()["home_collection"] is False


async def test_slot_capacity_and_calendar(client):
    lab_id, tok = await make_lab(client)
    await client.patch("/lab/settings", json={"slot_capacity": 1}, headers=bearer(tok))
    m1, m2 = bearer(member_token("m1")), bearer(member_token("m2"))

    r = await client.post("/orders", json=order_body(lab_id), headers=m1)
    assert r.status_code == 201
    assert (await client.post("/orders", json=order_body(lab_id), headers=m2)).status_code == 409  # slot full
    slots = (await client.get(f"/labs/{lab_id}/slots?date={TOMORROW()}", headers=m2)).json()["slots"]
    assert "09:00" not in [s["time"] for s in slots]

    # Cancelling frees the place.
    await client.post(f"/orders/{r.json()['id']}/cancel", headers=m1)
    assert (await client.post("/orders", json=order_body(lab_id), headers=m2)).status_code == 201

    month = TOMORROW()[:7]
    cal = (await client.get(f"/lab/calendar?month={month}", headers=bearer(tok))).json()
    day = next(d for d in cal["days"] if d["date"] == TOMORROW())
    assert day["total"] == 1 and day["by_status"] == {"cancelled": 1, "received": 1}
    assert (await client.get("/lab/calendar?month=2026-13", headers=bearer(tok))).status_code == 422


async def test_booking_rules_and_search(client):
    lab_id, tok = await make_lab(client)
    member = bearer(member_token("m1"))
    far = dict(ADDRESS, pincode="834002")
    r = await client.post("/orders", json=order_body(lab_id, home_collection=True, address=far), headers=member)
    assert r.status_code == 422 and "address" in r.json()["detail"]
    # Online payment refused while Razorpay isn't configured.
    assert (await client.post("/orders", json=order_body(lab_id, payment_method="online"), headers=member)).status_code == 422

    for i in range(3):
        p = {"name": f"Patient {i}", "age": 30, "gender": "M", "mobile": "9123456780"}
        await client.post("/orders", json=order_body(lab_id, patient=p, slot_time=f"1{i}:00"), headers=member)
    found = (await client.get("/lab/orders?q=patient 1", headers=bearer(tok))).json()
    assert [o["patient"]["name"] for o in found] == ["Patient 1"]
    assert len((await client.get("/lab/orders?q=(", headers=bearer(tok))).json()) == 0  # regex-safe


# ---------- Payments and refunds ----------

@pytest.fixture
def razorpay_on(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "razorpay_key_id", "rzp_test_key")
    monkeypatch.setattr(s, "razorpay_key_secret", "rzp_test_secret")
    monkeypatch.setattr(s, "razorpay_webhook_secret", "whsec_test")
    calls = {"refunds": []}

    async def create_order(amount, receipt, notes):
        return {"id": f"order_{receipt}", "amount": amount * 100}

    async def refund(payment_id, amount, notes):
        calls["refunds"].append((payment_id, amount))
        return {"id": f"rfnd_{payment_id}"}

    monkeypatch.setattr(razorpay, "create_order", create_order)
    monkeypatch.setattr(razorpay, "refund", refund)
    return calls


def webhook(event: dict, event_id: str):
    body = json.dumps(event).encode()
    sig = hmac.new(b"whsec_test", body, hashlib.sha256).hexdigest()
    return {"content": body, "headers": {"X-Razorpay-Signature": sig, "X-Razorpay-Event-Id": event_id,
                                         "Content-Type": "application/json"}}


async def test_online_payment_webhook_and_refund(client, razorpay_on):
    lab_id, tok = await make_lab(client)
    member = bearer(member_token("m1"))
    r = await client.post("/orders", json=order_body(lab_id, payment_method="online"), headers=member)
    assert r.status_code == 201
    order = r.json()
    rp_order = order["checkout"]["order_id"]
    assert order["checkout"]["amount"] == 39900 and order["checkout"]["key"] == "rzp_test_key"
    # The lab isn't told about an unpaid online order and can't confirm it.
    assert await client.db.notifications.count_documents({"template": "lab_new_order"}) == 0
    move = lambda to, **kw: client.patch(f"/lab/orders/{order['id']}/status", json={"to": to, **kw}, headers=bearer(tok))  # noqa: E731
    assert (await move("confirmed")).status_code == 409

    # Forged checkout signature is refused; a real one marks it paid.
    bad = {"razorpay_order_id": rp_order, "razorpay_payment_id": "pay_1", "razorpay_signature": "x"}
    assert (await client.post(f"/orders/{order['id']}/payment/verify", json=bad, headers=member)).status_code == 400
    sig = hmac.new(b"rzp_test_secret", f"{rp_order}|pay_1".encode(), hashlib.sha256).hexdigest()
    r = await client.post(f"/orders/{order['id']}/payment/verify", json={**bad, "razorpay_signature": sig}, headers=member)
    assert r.json()["payment"]["status"] == "paid"
    assert await client.db.notifications.count_documents({"template": "lab_new_order"}) == 1

    # The webhook arriving afterwards (twice) changes nothing.
    ev = {"event": "payment.captured", "payload": {"payment": {"entity": {"id": "pay_1", "order_id": rp_order, "amount": 39900}}}}
    assert (await client.post("/payments/razorpay/webhook", **webhook(ev, "evt_1"))).json()["ok"]
    assert (await client.post("/payments/razorpay/webhook", **webhook(ev, "evt_1"))).json().get("duplicate")
    assert await client.db.notifications.count_documents({"template": "lab_new_order"}) == 1
    forged = webhook(ev, "evt_2")
    forged["headers"]["X-Razorpay-Signature"] = "0" * 64
    assert (await client.post("/payments/razorpay/webhook", **forged)).status_code == 400

    # Cancelling a paid online order refunds it through Razorpay.
    assert (await move("confirmed")).status_code == 200
    r = await move("cancelled", reason="Lab closed")
    assert r.json()["payment"]["refund_status"] == "initiated"
    assert razorpay_on["refunds"] == [("pay_1", 399)]
    ev = {"event": "refund.processed", "payload": {"refund": {"entity": {"id": "rfnd_pay_1", "payment_id": "pay_1"}}}}
    await client.post("/payments/razorpay/webhook", **webhook(ev, "evt_3"))
    assert (await client.db.orders.find_one({"_id": order["id"]}))["payment"]["refund_status"] == "processed"


async def test_failed_refund_retry_and_late_payment(client, razorpay_on, monkeypatch):
    lab_id, tok = await make_lab(client)
    member = bearer(member_token("m1"))
    order = (await client.post("/orders", json=order_body(lab_id, payment_method="online"), headers=member)).json()

    # Payment window runs out → the job cancels the order and frees the slot.
    await client.db.orders.update_one({"_id": order["id"]}, {"$set": {"created_at": now() - timedelta(hours=1)}})
    assert await jobs.expire_unpaid_orders(client.db) == 1
    assert (await client.db.orders.find_one({"_id": order["id"]}))["status"] == "cancelled"

    # Money arrives late → it's refunded straight away; when Razorpay fails, admin can retry.
    async def broken_refund(*a):
        raise razorpay.RazorpayError("down")
    monkeypatch.setattr(razorpay, "refund", broken_refund)
    ev = {"event": "payment.captured", "payload": {"payment": {"entity": {"id": "pay_9", "order_id": order["checkout"]["order_id"], "amount": 39900}}}}
    await client.post("/payments/razorpay/webhook", **webhook(ev, "evt_9"))
    doc = await client.db.orders.find_one({"_id": order["id"]})
    assert doc["payment"]["status"] == "paid" and doc["payment"]["refund_status"] == "failed"

    async def ok_refund(pid, amt, notes):
        return {"id": "rfnd_ok"}
    monkeypatch.setattr(razorpay, "refund", ok_refund)
    admin = await admin_token(client)
    assert (await client.get("/admin/orders?refund_status=failed", headers=bearer(admin))).json()[0]["id"] == order["id"]
    r = await client.post(f"/admin/orders/{order['id']}/refund", headers=bearer(admin))
    assert r.json()["payment"]["refund_status"] == "initiated"


async def test_cash_refund_and_report_replacement(client):
    lab_id, tok = await make_lab(client)
    member = bearer(member_token("m1"))
    oid = (await client.post("/orders", json=order_body(lab_id), headers=member)).json()["id"]
    move = lambda to, **kw: client.patch(f"/lab/orders/{oid}/status", json={"to": to, **kw}, headers=bearer(tok))  # noqa: E731
    await move("confirmed")
    await move("sample_collected", collector_name="Ravi")  # cash paid
    r = await move("cancelled", reason="Sample haemolysed")
    assert r.json()["payment"]["refund_status"] == "manual_pending"
    r = await client.post(f"/lab/orders/{oid}/cash-refunded", headers=bearer(tok))
    assert r.json()["payment"]["refund_status"] == "processed"

    # A published report can be replaced; the member is told.
    oid = (await client.post("/orders", json=order_body(lab_id, slot_time="11:00"), headers=member)).json()["id"]
    for step in ("confirmed", ("sample_collected", "Ravi"), "in_lab"):
        to, who = (step, None) if isinstance(step, str) else step
        await move(to, collector_name=who) if who else await move(to)
    upload = lambda data: client.post(f"/lab/orders/{oid}/report", files={"file": ("r.pdf", data, "application/pdf")}, headers=bearer(tok))  # noqa: E731
    assert (await upload(b"not a pdf")).status_code == 415
    await upload(PDF)
    await move("result_published")
    assert (await upload(b"%PDF-1.4 corrected")).status_code == 200
    assert await client.db.notifications.count_documents({"template": "order_report_updated"}) == 1
    url = (await client.get(f"/orders/{oid}/report", headers=member)).json()["url"]
    r = await client.get(url.replace("http://localhost:8000", ""))
    assert r.content == b"%PDF-1.4 corrected" and r.headers["x-content-type-options"] == "nosniff"
    assert len(storagemod.get_storage().bucket.files) == 3 * 1 + 1  # 3 KYC docs + 1 report (old one deleted)
    events = [e["status"] for e in (await client.get(f"/orders/{oid}", headers=member)).json()["events"]]
    assert events[-1] == "result_published"  # internal events stay off the member tracker


# ---------- Notifications ----------

async def test_notification_delivery(client, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "smtp_host", "smtp.test")
    monkeypatch.setattr(s, "msg91_auth_key", "k")
    monkeypatch.setattr(s, "msg91_sms_template_id", "t")
    sent = []

    async def email(to, subject, body):
        sent.append(("email", to, subject))

    fail_sms = {"left": 1}

    async def sms(mobile, body):
        if fail_sms["left"]:
            fail_sms["left"] -= 1
            raise RuntimeError("MSG91 down")
        sent.append(("sms", mobile, body))

    monkeypatch.setattr(notifier, "send_email", email)
    monkeypatch.setattr(notifier, "send_sms", sms)

    lab_id, tok = await make_lab(client)
    await client.db.notifications.delete_many({})
    member = bearer(member_token("m1"))
    await client.post("/orders", json=order_body(lab_id, contact_email="sita@example.com"), headers=member)

    await notifier.process_batch(client.db)
    lab_note = await client.db.notifications.find_one({"template": "lab_new_order"})
    member_note = await client.db.notifications.find_one({"template": "order_received"})
    # Email went out; the failed SMS is retried later without re-sending the email.
    assert member_note["status"] == "queued" and member_note["channels_sent"] == {"email": True}
    assert lab_note["status"] == "sent"
    assert ("email", "ops@apexdiagnostics.in", "New booking SA-TST-100001") in sent
    await client.db.notifications.update_many({}, {"$set": {"next_attempt_at": now()}})
    await notifier.process_batch(client.db)
    assert (await client.db.notifications.find_one({"_id": member_note["_id"]}))["status"] == "sent"
    assert sum(1 for x in sent if x[1] == "sita@example.com") == 1
    assert any(x[0] == "sms" and x[1] == "9123456780" and "SA-TST-100001" in x[2] for x in sent)


async def test_invite_link_scrubbed_after_sending(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "smtp_host", "smtp.test")

    async def email(*a):
        pass
    monkeypatch.setattr(notifier, "send_email", email)
    await make_lab(client)
    await notifier.process_batch(client.db)
    invite = await client.db.notifications.find_one({"template": "lab_invite"})
    assert invite["status"] == "sent" and "link" not in invite["data"]


# ---------- Security fixes ----------

def test_weak_secrets_refused():
    with pytest.raises(ValueError):
        Settings(jwt_secret="change-me", member_jwt_secret="x" * 40)
    with pytest.raises(ValueError):
        Settings(jwt_secret="x" * 40, member_jwt_secret="short")


async def test_token_separation(client):
    s = get_settings()
    # A main-app token claiming admin is not an admin here.
    fake_admin = jwt.encode({"sub": "x", "role": "admin", "exp": now() + timedelta(hours=1)}, s.member_jwt_secret, algorithm="HS256")
    assert (await client.get("/admin/labs/applications", headers=bearer(fake_admin))).status_code == 401
    # A token without expiry is refused.
    no_exp = jwt.encode({"sub": "m", "role": "member"}, s.member_jwt_secret, algorithm="HS256")
    assert (await client.get("/orders", headers=bearer(no_exp))).status_code == 401
    # Our own tokens need our issuer.
    wrong_iss = jwt.encode({"sub": "a", "role": "admin", "iss": "other", "exp": now() + timedelta(hours=1)}, s.jwt_secret, algorithm="HS256")
    assert (await client.get("/admin/labs/applications", headers=bearer(wrong_iss))).status_code == 401
    assert (await client.get("/admin/labs/applications", headers=bearer(create_access_token("admin1", "admin")))).status_code == 200


async def test_admin_lockout_and_email_login(client):
    for _ in range(5):
        await client.post("/auth/admin/login", json={"username": "admin@suppai.in", "password": "wrong-password-1"})
    r = await client.post("/auth/admin/login", json={"username": "admin@suppai.in", "password": "adminpass123"})
    assert r.status_code == 429
    await client.db.admin_users.update_one({"_id": "admin1"}, {"$set": {"locked_until": None}})

    # Two branches with the same email: email login is ambiguous, usernames still work.
    await make_lab(client, "Apex Diagnostics Pvt Ltd", "ops@apexdiagnostics.in")
    await make_lab(client, "Apex Diagnostics Branch", "ops@apexdiagnostics.in")
    r = await client.post("/auth/lab/login", json={"username": "ops@apexdiagnostics.in", "password": "LabPassword2026"})
    assert r.status_code == 401
    r = await client.post("/auth/lab/login", json={"username": "apex.diagnostics.branch.ops", "password": "LabPassword2026"})
    assert r.status_code == 200


async def test_suspended_lab_loses_access(client):
    lab_id, tok = await make_lab(client)
    admin = bearer(await admin_token(client))
    assert (await client.post(f"/admin/labs/{lab_id}/suspend", headers=admin)).json()["status"] == "suspended"
    assert (await client.get("/lab/orders", headers=bearer(tok))).status_code == 403
    assert (await client.get("/tests?pincode=834001", headers=bearer(member_token("m")))).json() == []
    await client.post(f"/admin/labs/{lab_id}/activate", headers=admin)
    assert (await client.get("/lab/orders", headers=bearer(tok))).status_code == 200


async def test_upload_checks_and_double_accept(client):
    r = await client.post("/labs/applications", json={"centre": APPLICATION["centre"]})
    app_id, h = r.json()["id"], {"X-Draft-Token": r.json()["draft_token"]}
    fake = await client.post(f"/labs/applications/{app_id}/documents", data={"kind": "pan_card"},
                             files={"file": ("pan.pdf", b"<html>not a pdf", "application/pdf")}, headers=h)
    assert fake.status_code == 415
    for i in range(5):
        await client.post(f"/labs/applications/{app_id}/documents", data={"kind": "other"},
                          files={"file": (f"o{i}.pdf", PDF, "application/pdf")}, headers=h)
    r = await client.post(f"/labs/applications/{app_id}/documents", data={"kind": "other"},
                          files={"file": ("o6.pdf", PDF, "application/pdf")}, headers=h)
    assert r.status_code == 409

    # Double accept: the second click is a clean 409, not a second lab.
    lab_id, _ = await make_lab(client)
    app = await client.db.lab_applications.find_one({"lab_id": lab_id})
    await client.db.lab_applications.update_one({"_id": app["_id"]}, {"$set": {"status": "under_review"}})
    r = await client.post(f"/admin/labs/applications/{app['_id']}/accept", headers=bearer(await admin_token(client)))
    assert r.status_code == 409
    assert await client.db.labs.count_documents({}) == 1
    assert await client.db.lab_users.count_documents({}) == 1


async def test_stale_drafts_are_deleted(client):
    r = await client.post("/labs/applications", json={"centre": APPLICATION["centre"]})
    app_id, h = r.json()["id"], {"X-Draft-Token": r.json()["draft_token"]}
    await client.post(f"/labs/applications/{app_id}/documents", data={"kind": "pan_card"},
                      files={"file": ("pan.pdf", PDF, "application/pdf")}, headers=h)
    await client.db.lab_applications.update_one({"_id": app_id}, {"$set": {"updated_at": now() - timedelta(days=40)}})
    assert await jobs.delete_stale_drafts(client.db) == 1
    assert await client.db.lab_applications.count_documents({}) == 0
    assert storagemod.get_storage().bucket.files == {}
