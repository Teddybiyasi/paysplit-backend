import time
import uuid
from collections import defaultdict, deque

import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session as DbSession

from app.core.errors import forbidden, unauthorized
from app.core.security import decode_access_token
from app.db.session import get_db
from app.models import Session as UserSession, User
from app.ports.email import EmailProvider
from app.ports.payments import PaymentProvider
from app.ports.region import RegionRouter
from app.providers import get_email_provider, get_payment_provider, get_region_router

bearer = HTTPBearer(auto_error=False)


def client_ip(request: Request) -> str | None:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else None


def get_current_session(
    creds: HTTPAuthorizationCredentials | None = Depends(bearer), db: DbSession = Depends(get_db)
) -> tuple[User, UserSession]:
    if creds is None:
        raise unauthorized()
    try:
        payload = decode_access_token(creds.credentials)
    except jwt.ExpiredSignatureError:
        raise unauthorized("Access token expired", "token_expired")
    except jwt.PyJWTError:
        raise unauthorized("Invalid access token", "invalid_token")
    if payload.get("type") != "access":
        raise unauthorized("Invalid access token", "invalid_token")
    sess = db.get(UserSession, uuid.UUID(payload["sid"]))
    if sess is None or sess.revoked_at is not None:
        raise unauthorized("Session has been revoked", "session_revoked")
    user = db.get(User, sess.user_id)
    if user is None or not user.is_active:
        raise unauthorized("Account unavailable", "account_unavailable")
    return user, sess


def get_current_user(pair: tuple[User, UserSession] = Depends(get_current_session)) -> User:
    user, _ = pair
    if user.role == "user" and not user.email_verified_at:
        raise forbidden("Verify your email to continue", "email_not_verified")
    return user


def get_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != "admin":
        raise forbidden("Administrator access required", "admin_required")
    return user


def payments_dep() -> PaymentProvider:
    return get_payment_provider()


def email_dep() -> EmailProvider:
    return get_email_provider()


def router_dep() -> RegionRouter:
    return get_region_router()


class RateLimiter:
    """Simple in-memory sliding-window limiter for sensitive endpoints (per client IP + route)."""

    def __init__(self, limit: int, window_seconds: int):
        self.limit = limit
        self.window = window_seconds
        self.hits: dict[str, deque] = defaultdict(deque)

    def __call__(self, request: Request) -> None:
        from app.core.config import get_settings
        from app.core.errors import AppError

        if get_settings().app_env == "test":
            return
        key = f"{client_ip(request)}:{request.url.path}"
        now = time.time()
        q = self.hits[key]
        while q and q[0] < now - self.window:
            q.popleft()
        if len(q) >= self.limit:
            raise AppError(429, "rate_limited", "Too many requests, please try again later.")
        q.append(now)


auth_rate_limit = RateLimiter(limit=20, window_seconds=60)
