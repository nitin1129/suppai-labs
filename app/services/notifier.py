"""Sends the queued `notifications` by email (SMTP), SMS (MSG91) and WhatsApp (Meta Cloud API).

Each notification is claimed atomically, so several app workers can run this safely.
A channel that isn't configured is skipped. If every attempted channel fails, the notification is retried
with backoff up to NOTIFY_MAX_ATTEMPTS times, then marked failed.
"""
import asyncio
import logging
import smtplib
import ssl
from datetime import timedelta
from email.message import EmailMessage

import httpx
from pymongo import ReturnDocument

from app.config import get_settings
from app.security import now

log = logging.getLogger("suppai.labs.notify")

# template -> (email subject, message). Fields come from the notification's data.
TEMPLATES: dict[str, tuple[str, str]] = {
    "lab_invite": ("Your SuppAI lab login",
                   "Welcome to SuppAI Labs. Your username is {username}. Set your password here (valid 24 hours): {link}"),
    "lab_application_submitted": ("SuppAI lab application received",
                                  "We have received your lab application {reference}. We will review it and get back to you."),
    "lab_application_hold": ("Action needed on your SuppAI lab application",
                             "Your application {reference} is on hold. Please fix the following and resubmit: {note}"),
    "lab_application_reject": ("Your SuppAI lab application",
                               "We are unable to accept your application {reference}. Reason: {note}"),
    "lab_new_order": ("New booking {reference}",
                      "New booking {reference}: {test} for {patient} on {date} at {time}. Please confirm it in your SuppAI dashboard."),
    "order_received": ("Booking placed: {reference}",
                       "Your booking {reference} for {test} at {lab} on {date} at {time} has been placed."),
    "order_confirmed": ("Booking confirmed: {reference}",
                        "{lab} has confirmed your booking {reference} for {test} on {date} at {time}."),
    "order_sample_collected": ("Sample collected: {reference}",
                               "Your sample for {test} ({reference}) has been collected."),
    "order_in_lab": ("Processing in lab: {reference}", "Your sample for {test} ({reference}) is being processed at {lab}."),
    "order_result_published": ("Your report is ready: {reference}",
                               "Your {test} report ({reference}) is ready. Download it from Track → Tests on SuppAI."),
    "order_report_updated": ("Your report was updated: {reference}",
                             "{lab} has uploaded a corrected {test} report ({reference}). Download it from Track → Tests on SuppAI."),
    "order_cancelled": ("Booking cancelled: {reference}", "Your booking {reference} for {test} has been cancelled."),
    "payment_received": ("Payment received: {reference}", "We have received Rs {amount} for booking {reference}."),
    "refund_initiated": ("Refund started: {reference}",
                         "A refund of Rs {amount} for booking {reference} has been started. It usually reaches you in 5-7 working days."),
    "refund_processed": ("Refund completed: {reference}", "Your refund for booking {reference} has been completed."),
}


class _Safe(dict):
    def __missing__(self, key):
        return ""


def render(template: str, data: dict) -> tuple[str, str]:
    subject, body = TEMPLATES.get(template, ("SuppAI update", "{status} — {reference}"))
    d = _Safe({k: ("" if v is None else v) for k, v in data.items()})
    return subject.format_map(d), body.format_map(d)


def _in_mobile(mobile: str) -> str:
    digits = "".join(c for c in mobile if c.isdigit())
    return digits if len(digits) > 10 else f"91{digits[-10:]}"


# ---------- Channels ----------

def _send_email_sync(to: str, subject: str, body: str) -> None:
    s = get_settings()
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = s.smtp_from, to, subject
    msg.set_content(body)
    ctx = ssl.create_default_context()
    if s.smtp_ssl:
        server = smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, context=ctx, timeout=20)
    else:
        server = smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=20)
        server.starttls(context=ctx)
    with server:
        if s.smtp_user:
            server.login(s.smtp_user, s.smtp_password)
        server.send_message(msg)


async def send_email(to: str, subject: str, body: str) -> None:
    await asyncio.to_thread(_send_email_sync, to, subject, body)


async def send_sms(mobile: str, body: str) -> None:
    """MSG91 Flow API. The DLT-approved template must contain one variable named `message`."""
    s = get_settings()
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(
            "https://control.msg91.com/api/v5/flow",
            headers={"authkey": s.msg91_auth_key, "content-type": "application/json"},
            json={"template_id": s.msg91_sms_template_id, "short_url": "0",
                  "recipients": [{"mobiles": _in_mobile(mobile), "message": body[:300]}]},
        )
    if r.status_code >= 400 or r.json().get("type") == "error":
        raise RuntimeError(f"MSG91 {r.status_code}: {r.text[:200]}")


async def send_whatsapp(mobile: str, body: str) -> None:
    """Meta WhatsApp Cloud API. Business-initiated messages need an approved template with one body variable."""
    s = get_settings()
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(
            f"https://graph.facebook.com/v21.0/{s.whatsapp_phone_number_id}/messages",
            headers={"Authorization": f"Bearer {s.whatsapp_token}"},
            json={
                "messaging_product": "whatsapp",
                "to": _in_mobile(mobile),
                "type": "template",
                "template": {
                    "name": s.whatsapp_template,
                    "language": {"code": s.whatsapp_template_lang},
                    # Template variables can't contain new lines.
                    "components": [{"type": "body", "parameters": [{"type": "text", "text": " ".join(body.split())[:1000]}]}],
                },
            },
        )
    if r.status_code >= 400:
        raise RuntimeError(f"WhatsApp {r.status_code}: {r.text[:200]}")


# ---------- Delivery ----------

async def _recipients(db, to: dict) -> dict:
    """Resolves {"lab_id"} to the lab's email and phone; otherwise uses the email/mobile given."""
    out = {"email": to.get("email"), "mobile": to.get("mobile")}
    if lab_id := to.get("lab_id"):
        lab = await db.labs.find_one({"_id": lab_id}, {"email": 1, "contact_phone": 1})
        if lab:
            out["email"] = out["email"] or lab.get("email")
            out["mobile"] = out["mobile"] or lab.get("contact_phone")
    return out


def _channels(rcpt: dict) -> list[str]:
    s = get_settings()
    ch = []
    if rcpt.get("email") and s.smtp_host:
        ch.append("email")
    if rcpt.get("mobile") and s.msg91_auth_key and s.msg91_sms_template_id:
        ch.append("sms")
    if rcpt.get("mobile") and s.whatsapp_token and s.whatsapp_phone_number_id:
        ch.append("whatsapp")
    return ch


async def deliver(db, n: dict) -> None:
    s = get_settings()
    rcpt = await _recipients(db, n["to"])
    channels = _channels(rcpt)
    subject, body = render(n["template"], n.get("data", {}))
    done = dict(n.get("channels_sent") or {})
    errors = {}
    for ch in channels:
        if done.get(ch):  # sent on an earlier attempt
            continue
        try:
            if ch == "email":
                await send_email(rcpt["email"], subject, body)
            elif ch == "sms":
                await send_sms(rcpt["mobile"], body)
            else:
                await send_whatsapp(rcpt["mobile"], body)
            done[ch] = True
        except Exception as e:  # noqa: BLE001 — any provider failure is recorded and retried
            errors[ch] = str(e)[:300]
            log.warning("notification %s via %s failed: %s", n["_id"], ch, e)

    attempts = n.get("attempts", 0) + 1
    update: dict = {"attempts": attempts, "channels_sent": done, "errors": errors, "updated_at": now()}
    if not channels:
        update["status"] = "skipped"  # nothing configured for this recipient
    elif not errors:
        update["status"] = "sent"
        update["sent_at"] = now()
    elif attempts >= s.notify_max_attempts:
        update["status"] = "failed" if not done else "partial"
    else:
        update["status"] = "queued"
        update["next_attempt_at"] = now() + timedelta(minutes=2 ** attempts)
    unset = {}
    if update["status"] in ("sent", "partial", "failed", "skipped") and "link" in n.get("data", {}):
        unset["data.link"] = ""  # don't keep one-time set-password links lying around
    await db.notifications.update_one({"_id": n["_id"]}, {"$set": update, **({"$unset": unset} if unset else {})})


async def process_batch(db, limit: int = 20) -> int:
    count = 0
    t = now()
    # Anything stuck in "sending" (worker crashed mid-send) is retried.
    await db.notifications.update_many(
        {"status": "sending", "claimed_at": {"$lt": t - timedelta(minutes=5)}}, {"$set": {"status": "queued"}}
    )
    while count < limit:
        n = await db.notifications.find_one_and_update(
            {"status": "queued", "$or": [{"next_attempt_at": {"$exists": False}}, {"next_attempt_at": {"$lte": t}}]},
            {"$set": {"status": "sending", "claimed_at": t}},
            sort=[("created_at", 1)],
            return_document=ReturnDocument.AFTER,
        )
        if not n:
            break
        await deliver(db, n)
        count += 1
    return count
