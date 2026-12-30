import logging
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Notification, User
from app.ports.email import EmailProvider

logger = logging.getLogger(__name__)


def format_naira(kobo: int) -> str:
    sign = "-" if kobo < 0 else ""
    kobo = abs(int(kobo))
    return f"{sign}NGN {kobo // 100:,}.{kobo % 100:02d}"


def notify(
    db: Session,
    email: EmailProvider | None,
    user: User,
    *,
    event_key: str,
    type_: str,
    title: str,
    body: str,
    mandatory_email: bool = False,
    send_email: bool = True,
) -> Notification | None:
    """Create an in-app notification and send email. Duplicate event keys are ignored."""
    existing = db.scalar(
        select(Notification).where(Notification.user_id == user.id, Notification.event_key == event_key)
    )
    if existing:
        return None
    note = Notification(user_id=user.id, event_key=event_key, type=type_, title=title, body=body)
    db.add(note)
    db.flush()
    if send_email and email is not None and (user.notify_email or mandatory_email):
        try:
            ok = email.send(user.email, title, f"Hi {user.first_name},\n\n{body}\n\n— PaySplit")
            note.email_status = "sent" if ok else "failed"
        except Exception:
            note.email_status = "failed"
            logger.warning("notification email failed")
    else:
        note.email_status = "skipped"
    return note


def send_direct_email(email: EmailProvider, to: str, subject: str, body: str) -> bool:
    try:
        return email.send(to, subject, body)
    except Exception:
        logger.warning("direct email failed")
        return False


def new_event_key(prefix: str) -> str:
    return f"{prefix}:{uuid.uuid4()}"
