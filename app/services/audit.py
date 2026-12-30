import uuid

from sqlalchemy.orm import Session

from app.models import AuditLog

SENSITIVE_KEYS = {"password", "token", "id_number", "bvn", "nin", "secret", "refresh_token"}


def audit(
    db: Session,
    action: str,
    *,
    actor_id: uuid.UUID | None = None,
    actor_role: str | None = None,
    entity_type: str | None = None,
    entity_id: object | None = None,
    target_user_id: uuid.UUID | None = None,
    ip: str | None = None,
    metadata: dict | None = None,
) -> None:
    clean = None
    if metadata:
        clean = {k: v for k, v in metadata.items() if k.lower() not in SENSITIVE_KEYS}
    db.add(
        AuditLog(
            actor_user_id=actor_id,
            actor_role=actor_role,
            action=action,
            entity_type=entity_type,
            entity_id=str(entity_id) if entity_id is not None else None,
            target_user_id=target_user_id,
            ip_address=ip,
            metadata_json=clean,
        )
    )
