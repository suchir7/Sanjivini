from __future__ import annotations
from datetime import datetime, timedelta, timezone
from typing import Callable
import jwt
from fastapi import Depends, HTTPException, Request
from app.core.config import settings


def _token_payload(token: str) -> dict:
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])
        if not payload.get("sub") or not payload.get("role"):
            raise ValueError("missing claims")
        return payload
    except Exception as exc:
        raise HTTPException(status_code=401, detail="Invalid or expired authentication token") from exc


def issue_token(subject: str, role: str, name: str = "Staff") -> tuple[str, int]:
    if settings.auth_enabled and len(settings.jwt_secret) < 32:
        raise RuntimeError("JWT_SECRET must be at least 32 characters when authentication is enabled")
    expires = datetime.now(timezone.utc) + timedelta(minutes=settings.jwt_exp_minutes)
    payload = {"sub": subject, "role": role, "name": name, "exp": expires}
    return jwt.encode(payload, settings.jwt_secret, algorithm="HS256"), settings.jwt_exp_minutes * 60


def current_user(request: Request) -> dict:
    if not settings.auth_enabled:
        return {"sub": "development", "role": "SUPER_ADMIN", "name": "Development Staff"}
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Authentication required")
    return _token_payload(header.split(" ", 1)[1].strip())


def require_roles(*roles: str) -> Callable:
    allowed = {r.upper() for r in roles}
    def dependency(user: dict = Depends(current_user)) -> dict:
        if allowed and str(user.get("role", "")).upper() not in allowed:
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        return user
    return dependency
