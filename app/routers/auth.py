from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, status
from pymongo import ReturnDocument

from app.config import get_settings
from app.db import get_db
from app.deps import rate_limit
from app.schemas import LoginRequest, SetPasswordRequest, TokenResponse
from app.security import (
    aware,
    create_access_token,
    hash_password,
    now,
    password_problems,
    sha256,
    verify_password,
)
from app.services.common import audit

router = APIRouter(prefix="/auth", tags=["Auth"])

BAD_LOGIN = "Wrong username or password"
LOCKED = "Too many attempts. Try again in a few minutes."
login_limit = Depends(rate_limit("login", 30, 900))


async def _check_password(collection, user: dict | None, password: str) -> None:
    """Shared lockout logic for lab and admin users. Same answer whether or not the user exists."""
    s = get_settings()
    if user and (locked := aware(user.get("locked_until"))) and locked > now():
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, LOCKED)
    if verify_password(password, user.get("password_hash") if user else None):
        return
    if user:
        # Atomic increment, so parallel guesses can't slip past the limit.
        doc = await collection.find_one_and_update(
            {"_id": user["_id"]}, {"$inc": {"failed_logins": 1}}, return_document=ReturnDocument.AFTER
        )
        if doc.get("failed_logins", 0) >= s.login_max_failures:
            await collection.update_one(
                {"_id": user["_id"]},
                {"$set": {"failed_logins": 0, "locked_until": now() + timedelta(minutes=s.login_lock_minutes)}},
            )
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, BAD_LOGIN)


@router.post("/lab/login", response_model=TokenResponse, dependencies=[login_limit])
async def lab_login(body: LoginRequest):
    db = get_db()
    ident = body.username.strip().lower()
    user = await db.lab_users.find_one({"username": ident})
    if not user and "@" in ident:
        # Email works only when it belongs to exactly one lab login (lab chains often share one email).
        matches = await db.lab_users.find({"email": ident}).to_list(2)
        user = matches[0] if len(matches) == 1 else None

    # A user who hasn't set a password yet has no hash, so this fails like any wrong password.
    await _check_password(db.lab_users, user, body.password)

    lab = await db.labs.find_one({"_id": user["lab_id"]}, {"status": 1})
    if not lab or lab["status"] != "active":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This lab is not active")

    await db.lab_users.update_one(
        {"_id": user["_id"]}, {"$set": {"failed_logins": 0, "locked_until": None, "last_login_at": now()}}
    )
    return TokenResponse(access_token=create_access_token(user["_id"], "lab", lab_id=user["lab_id"]))


@router.post("/lab/set-password", response_model=TokenResponse, dependencies=[login_limit])
async def lab_set_password(body: SetPasswordRequest):
    db = get_db()
    user = await db.lab_users.find_one({"invite_token_hash": sha256(body.token)})
    expires = aware(user.get("invite_expires_at")) if user else None
    if not user or not expires or expires < now():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "This link is invalid or has expired. Ask SuppAI for a new one.")
    problems = password_problems(body.password)
    if problems:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Password needs " + ", ".join(problems))

    result = await db.lab_users.update_one(
        {"_id": user["_id"], "invite_token_hash": sha256(body.token)},
        {
            "$set": {
                "password_hash": hash_password(body.password),
                "must_set_password": False,
                "password_set_at": now(),
                "failed_logins": 0,
                "locked_until": None,
            },
            "$unset": {"invite_token_hash": "", "invite_expires_at": ""},
        },
    )
    if result.modified_count == 0:  # used twice at the same moment
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "This link is invalid or has expired. Ask SuppAI for a new one.")
    await audit(db, user["_id"], "lab_user.password_set", user["lab_id"])
    return TokenResponse(access_token=create_access_token(user["_id"], "lab", lab_id=user["lab_id"]))


@router.post("/admin/login", response_model=TokenResponse, dependencies=[login_limit])
async def admin_login(body: LoginRequest):
    db = get_db()
    admin = await db.admin_users.find_one({"email": body.username.strip().lower()})
    await _check_password(db.admin_users, admin, body.password)
    await db.admin_users.update_one(
        {"_id": admin["_id"]}, {"$set": {"failed_logins": 0, "locked_until": None, "last_login_at": now()}}
    )
    await audit(db, admin["_id"], "admin.login", admin["_id"])
    return TokenResponse(access_token=create_access_token(admin["_id"], "admin"))
