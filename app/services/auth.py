import re
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import bad_request, conflict, unauthorized
from app.core.security import (
    create_access_token,
    hash_password,
    hash_token,
    new_token,
    verify_password,
)
from app.models import OneTimeToken, Session as UserSession, User
from app.ports.email import EmailProvider
from app.services.audit import audit
from app.services.notifications import send_direct_email

PASSWORD_RULES = "At least 8 characters, with an uppercase letter, a lowercase letter and a digit."


def validate_password(password: str) -> None:
    if (len(password) < 8 or not re.search(r"[A-Z]", password) or not re.search(r"[a-z]", password)
            or not re.search(r"\d", password)):
        raise bad_request(f"Password too weak. {PASSWORD_RULES}", "weak_password")


def _issue_session(db: Session, user: User, family_id: uuid.UUID | None, user_agent: str | None,
                   ip: str | None) -> dict:
    s = get_settings()
    refresh = new_token()
    sess = UserSession(
        user_id=user.id,
        refresh_token_hash=hash_token(refresh),
        family_id=family_id or uuid.uuid4(),
        user_agent=(user_agent or "")[:255] or None,
        ip_address=ip,
        expires_at=datetime.now(timezone.utc) + timedelta(days=s.refresh_token_days),
    )
    db.add(sess)
    db.flush()
    return {
        "access_token": create_access_token(str(user.id), user.role, str(sess.id)),
        "refresh_token": refresh,
        "token_type": "bearer",
        "expires_in": s.access_token_minutes * 60,
        "session_id": str(sess.id),
    }


def _create_one_time(db: Session, user: User, purpose: str, ttl: timedelta) -> str:
    token = new_token()
    db.add(OneTimeToken(user_id=user.id, purpose=purpose, token_hash=hash_token(token),
                        expires_at=datetime.now(timezone.utc) + ttl))
    db.flush()
    return token


def _consume_one_time(db: Session, token: str, purpose: str) -> OneTimeToken:
    row = db.scalar(select(OneTimeToken).where(OneTimeToken.token_hash == hash_token(token),
                                               OneTimeToken.purpose == purpose))
    if row is None or row.used_at is not None or row.expires_at < datetime.now(timezone.utc):
        raise bad_request("Invalid or expired token", "invalid_token")
    row.used_at = datetime.now(timezone.utc)
    return row


def signup(db: Session, email_provider: EmailProvider, *, first_name: str, last_name: str, email: str, password: str,
           confirm_password: str, ip: str | None) -> User:
    if password != confirm_password:
        raise bad_request("Password and confirm password must match", "password_mismatch")
    validate_password(password)
    email = email.strip().lower()
    if db.scalar(select(User).where(User.email == email)):
        raise conflict("An account with this email already exists", "email_taken")
    user = User(email=email, password_hash=hash_password(password), first_name=first_name.strip(),
                last_name=last_name.strip(), role="user")
    db.add(user)
    db.flush()
    token = _create_one_time(db, user, "email_verification", timedelta(hours=get_settings().email_verification_hours))
    audit(db, "auth.signup", actor_id=user.id, actor_role="user", entity_type="user", entity_id=user.id, ip=ip)
    link = f"{get_settings().public_base_url}{get_settings().api_prefix}/auth/verify-email"
    send_direct_email(email_provider, user.email, "Verify your PaySplit email",
                      f"Hi {user.first_name},\n\nVerify your email by sending this token to {link}:\n\n{token}\n")
    return user


def resend_verification(db: Session, email_provider: EmailProvider, email: str) -> None:
    user = db.scalar(select(User).where(User.email == email.strip().lower()))
    if user is None or user.email_verified_at:
        return
    token = _create_one_time(db, user, "email_verification", timedelta(hours=get_settings().email_verification_hours))
    send_direct_email(email_provider, user.email, "Verify your PaySplit email", f"Your verification token:\n\n{token}\n")


def verify_email(db: Session, token: str) -> User:
    row = _consume_one_time(db, token, "email_verification")
    user = db.get(User, row.user_id)
    user.email_verified_at = datetime.now(timezone.utc)
    audit(db, "auth.email_verified", actor_id=user.id, actor_role=user.role, entity_type="user", entity_id=user.id)
    return user


def login(db: Session, email_provider: EmailProvider, *, email: str, password: str, role: str | None,
          user_agent: str | None, ip: str | None) -> dict:
    user = db.scalar(select(User).where(User.email == email.strip().lower()))
    if user is None or not verify_password(password, user.password_hash) or not user.is_active:
        audit(db, "auth.login_failed", actor_id=user.id if user else None, ip=ip)
        raise unauthorized("Invalid email or password", "invalid_credentials")
    if role == "admin" and user.role != "admin":
        raise unauthorized("Invalid email or password", "invalid_credentials")
    if user.role == "user" and not user.email_verified_at:
        raise unauthorized("Verify your email before signing in", "email_not_verified")
    tokens = _issue_session(db, user, None, user_agent, ip)
    audit(db, "auth.login", actor_id=user.id, actor_role=user.role, entity_type="session",
          entity_id=tokens["session_id"], ip=ip)
    from app.services.notifications import notify

    notify(db, email_provider, user, event_key=f"login:{tokens['session_id']}", type_="security_alert",
           title="New sign-in to your PaySplit account",
           body="A new sign-in to your account was detected. If this wasn't you, reset your password.")
    return tokens


def refresh(db: Session, refresh_token: str, user_agent: str | None, ip: str | None) -> dict:
    sess = db.scalar(select(UserSession).where(UserSession.refresh_token_hash == hash_token(refresh_token)))
    if sess is None:
        raise unauthorized("Invalid refresh token", "invalid_refresh_token")
    now = datetime.now(timezone.utc)
    if sess.revoked_at is not None:
        # Reuse of a rotated token: revoke the whole family.
        db.execute(update(UserSession).where(UserSession.family_id == sess.family_id, UserSession.revoked_at.is_(None))
                   .values(revoked_at=now))
        audit(db, "auth.refresh_reuse_detected", actor_id=sess.user_id, entity_type="session", entity_id=sess.id, ip=ip)
        db.commit()
        raise unauthorized("Refresh token has been revoked", "refresh_token_reused")
    if sess.expires_at < now:
        raise unauthorized("Refresh token expired", "refresh_token_expired")
    user = db.get(User, sess.user_id)
    sess.revoked_at = now
    tokens = _issue_session(db, user, sess.family_id, user_agent, ip)
    sess.replaced_by_id = uuid.UUID(tokens["session_id"])
    return tokens


def logout(db: Session, session_id: uuid.UUID, user: User) -> None:
    sess = db.get(UserSession, session_id)
    if sess and sess.user_id == user.id and sess.revoked_at is None:
        sess.revoked_at = datetime.now(timezone.utc)
    audit(db, "auth.logout", actor_id=user.id, actor_role=user.role, entity_type="session", entity_id=session_id)


def forgot_password(db: Session, email_provider: EmailProvider, email: str, role: str | None = None) -> None:
    user = db.scalar(select(User).where(User.email == email.strip().lower()))
    if user is None or (role == "admin" and user.role != "admin"):
        return  # do not reveal whether the account exists
    token = _create_one_time(db, user, "password_reset", timedelta(minutes=get_settings().password_reset_minutes))
    audit(db, "auth.password_reset_requested", actor_id=user.id, actor_role=user.role, entity_type="user",
          entity_id=user.id)
    send_direct_email(email_provider, user.email, "Reset your PaySplit password",
                      f"Use this token to reset your password (expires in "
                      f"{get_settings().password_reset_minutes} minutes):\n\n{token}\n")


def reset_password(db: Session, token: str, new_password: str) -> None:
    validate_password(new_password)
    row = _consume_one_time(db, token, "password_reset")
    user = db.get(User, row.user_id)
    user.password_hash = hash_password(new_password)
    db.execute(update(UserSession).where(UserSession.user_id == user.id, UserSession.revoked_at.is_(None))
               .values(revoked_at=datetime.now(timezone.utc)))
    audit(db, "auth.password_reset", actor_id=user.id, actor_role=user.role, entity_type="user", entity_id=user.id)


def change_password(db: Session, user: User, current: str, new_password: str, keep_session: uuid.UUID | None) -> None:
    if not verify_password(current, user.password_hash):
        raise bad_request("Current password is incorrect", "invalid_credentials")
    validate_password(new_password)
    user.password_hash = hash_password(new_password)
    stmt = update(UserSession).where(UserSession.user_id == user.id, UserSession.revoked_at.is_(None))
    if keep_session:
        stmt = stmt.where(UserSession.id != keep_session)
    db.execute(stmt.values(revoked_at=datetime.now(timezone.utc)))
    audit(db, "auth.password_changed", actor_id=user.id, actor_role=user.role, entity_type="user", entity_id=user.id)
