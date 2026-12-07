import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import bcrypt
import jwt

from app.config import get_settings

# Slots, "today" and paused dates are in India time regardless of the server's timezone.
IST = ZoneInfo("Asia/Kolkata")


def now() -> datetime:
    return datetime.now(timezone.utc)


def aware(dt: datetime | None) -> datetime | None:
    """MongoDB returns naive UTC datetimes; make them timezone-aware."""
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def local_now() -> datetime:
    return datetime.now(IST).replace(tzinfo=None)


def local_today():
    return local_now().date()


# ---------- Passwords ----------

def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, hashed: str | None) -> bool:
    if not hashed:
        # Burn similar time so a missing hash isn't distinguishable by timing.
        bcrypt.checkpw(b"x", _DUMMY_HASH)
        return False
    return bcrypt.checkpw(password.encode(), hashed.encode())


_DUMMY_HASH = bcrypt.hashpw(b"dummy-password", bcrypt.gensalt())

PASSWORD_MIN_LENGTH = 10


def password_problems(password: str) -> list[str]:
    problems = []
    if len(password) < PASSWORD_MIN_LENGTH:
        problems.append(f"at least {PASSWORD_MIN_LENGTH} characters")
    if not any(c.isdigit() for c in password):
        problems.append("a number")
    if not any(c.isalpha() for c in password):
        problems.append("a letter")
    if len(password.encode()) > 72:
        problems.append("at most 72 bytes")
    return problems


def new_token() -> str:
    return secrets.token_urlsafe(32)


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# ---------- Access tokens ----------

def create_access_token(sub: str, role: str, **claims) -> str:
    """Admin and lab tokens, signed with this service's own secret and issuer."""
    s = get_settings()
    payload = {
        "sub": sub,
        "role": role,
        "iss": s.jwt_issuer,
        "iat": now(),
        "exp": now() + timedelta(minutes=s.access_token_minutes),
        **claims,
    }
    return jwt.encode(payload, s.jwt_secret, algorithm=s.jwt_algorithm)


def decode_access_token(token: str) -> dict:
    """Accepts our own admin/lab tokens, or member tokens signed by the main SuppAI app.

    A token signed with the member secret is only ever accepted as role=member, so a token from the
    main app can never act as an admin or lab here, and our admin/lab tokens are useless in the main app.
    """
    s = get_settings()
    opts = {"require": ["exp", "sub"]}
    try:
        return jwt.decode(token, s.jwt_secret, algorithms=[s.jwt_algorithm], issuer=s.jwt_issuer, options=opts)
    except jwt.InvalidSignatureError:
        pass
    claims = jwt.decode(token, s.member_jwt_secret, algorithms=[s.jwt_algorithm], options=opts)
    if claims.get("role") != "member":
        raise jwt.InvalidTokenError("member secret can only sign member tokens")
    return claims


# ---------- Signed file links ----------

def _file_key() -> bytes:
    # Derived from, but not equal to, the JWT secret, so the two uses never share a key.
    return hmac.new(get_settings().jwt_secret.encode(), b"suppai-labs/file-links", hashlib.sha256).digest()


def sign(value: str, expires_at: int) -> str:
    return hmac.new(_file_key(), f"{value}:{expires_at}".encode(), hashlib.sha256).hexdigest()


def verify_signature(value: str, expires_at: int, signature: str) -> bool:
    if expires_at < int(now().timestamp()):
        return False
    return hmac.compare_digest(sign(value, expires_at), signature)
