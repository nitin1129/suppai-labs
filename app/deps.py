from dataclasses import dataclass

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import get_settings
from app.db import get_db
from app.security import decode_access_token
from app.services.ratelimit import hit

bearer = HTTPBearer(auto_error=False)


@dataclass
class Principal:
    id: str
    role: str
    lab_id: str | None = None


def _principal(creds: HTTPAuthorizationCredentials | None) -> Principal:
    if creds is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not signed in")
    try:
        claims = decode_access_token(creds.credentials)
    except jwt.PyJWTError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token")
    return Principal(id=str(claims["sub"]), role=claims.get("role", ""), lab_id=claims.get("lab_id"))


def require_role(role: str):
    async def dep(creds: HTTPAuthorizationCredentials | None = Depends(bearer)) -> Principal:
        p = _principal(creds)
        if p.role != role:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Not allowed")
        if role == "lab":
            if not p.lab_id:
                raise HTTPException(status.HTTP_403_FORBIDDEN, "Token has no lab")
            # A suspended lab loses access immediately, not when its token expires.
            lab = await get_db().labs.find_one({"_id": p.lab_id}, {"status": 1})
            if not lab or lab["status"] != "active":
                raise HTTPException(status.HTTP_403_FORBIDDEN, "This lab is not active")
        return p

    return dep


current_lab = require_role("lab")
current_admin = require_role("admin")
current_member = require_role("member")


def client_ip(request: Request) -> str:
    if get_settings().trust_proxy:
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def rate_limit(bucket: str, limit: int, window_seconds: int):
    """Per-IP limit, counted in MongoDB so it holds across workers."""

    async def dep(request: Request) -> None:
        if not await hit(get_db(), f"{bucket}:{client_ip(request)}", limit, window_seconds):
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests. Please wait and try again.")

    return dep
