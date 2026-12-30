import logging
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, conflict, kyc_required
from app.core.security import decrypt_pii, encrypt_pii, mask_identifier
from app.models import CollectionAccount, KycVerification, User
from app.ports.email import EmailProvider
from app.ports.payments import PaymentError, PaymentProvider
from app.ports.verification import KycStartRequest, VerificationError, VerificationProvider
from app.ports.region import RegionRouter
from app.services.audit import audit
from app.services.notifications import notify

logger = logging.getLogger(__name__)


def latest_verification(db: Session, user_id: uuid.UUID) -> KycVerification | None:
    return db.scalar(
        select(KycVerification).where(KycVerification.user_id == user_id).order_by(KycVerification.created_at.desc())
    )


def start_kyc(db: Session, router: RegionRouter, user: User, id_type: str, id_number: str,
             date_of_birth: str | None) -> KycVerification:
    if not user.email_verified_at:
        raise bad_request("Verify your email before starting KYC", "email_not_verified")
    if not user.country or not user.phone:
        raise bad_request("Complete profile setup (country and phone number) before KYC", "profile_incomplete")
    if user.kyc_status == "approved":
        raise conflict("KYC is already approved", "kyc_already_approved")
    region = router.region_for_country(user.country)
    if region == "nigeria" and id_type not in ("bvn", "nin"):
        raise bad_request("Choose either BVN or NIN", "invalid_id_type")
    if region == "nigeria" and (not id_number.isdigit() or len(id_number) != 11):
        raise bad_request("NIN and BVN must be 11 digits", "invalid_id_number")

    provider: VerificationProvider = router.for_country(user.country)
    reference = f"kyc-{uuid.uuid4().hex}"
    record = KycVerification(
        user_id=user.id,
        provider=provider.name,
        region=region,
        id_type=id_type,
        id_number_encrypted=encrypt_pii(id_number),
        id_number_masked=mask_identifier(id_number),
        provider_reference=reference,
        status="pending",
    )
    db.add(record)
    db.flush()
    try:
        result = provider.start_kyc(
            KycStartRequest(reference, id_type, id_number, user.first_name, user.last_name, date_of_birth)
        )
        record.identity_status = result.status
        record.failure_reason = result.reason
        record.provider_payload = result.raw or None
    except VerificationError as exc:
        record.identity_status = "in_review"
        record.failure_reason = "Verification provider unavailable; we will retry"
        logger.warning("kyc provider error: %s", exc.__class__.__name__)
    _recompute(record)
    user.kyc_status = _user_status(record)
    audit(db, "kyc.started", actor_id=user.id, actor_role=user.role, entity_type="kyc", entity_id=record.id,
          target_user_id=user.id, metadata={"id_type": id_type, "identity_status": record.identity_status})
    return record


def submit_liveness(db: Session, router: RegionRouter, payments: PaymentProvider, email: EmailProvider | None,
                    user: User, image_base64: str) -> KycVerification:
    record = latest_verification(db, user.id)
    if record is None:
        raise bad_request("Start KYC with your NIN or BVN first", "kyc_not_started")
    if record.identity_status != "approved":
        raise bad_request("Identity check must be approved before liveness", "identity_not_approved")
    provider = router.for_provider_name(record.provider)
    try:
        result = provider.check_liveness(image_base64)
        record.liveness_status = "approved" if result.passed else "rejected"
        if not result.passed:
            record.failure_reason = "Liveness check failed; you can retry"
    except VerificationError:
        record.liveness_status = "in_review"
        record.failure_reason = "Liveness provider unavailable"
    _recompute(record)
    user.kyc_status = _user_status(record)
    audit(db, "kyc.liveness", actor_id=user.id, actor_role=user.role, entity_type="kyc", entity_id=record.id,
          target_user_id=user.id, metadata={"liveness_status": record.liveness_status, "status": record.status})
    if record.status in ("approved", "rejected"):
        _after_decision(db, payments, email, user, record)
    return record


def apply_kyc_webhook(db: Session, payments: PaymentProvider, email: EmailProvider | None, provider_reference: str,
                      status: str) -> KycVerification | None:
    record = db.scalar(select(KycVerification).where(KycVerification.provider_reference == provider_reference))
    if record is None:
        return None
    user = db.get(User, record.user_id)
    if record.status == "approved":
        return record  # final state does not regress
    if status in ("approved", "rejected", "in_review", "pending"):
        record.identity_status = status if status != "pending" else record.identity_status
        if status == "approved" and record.liveness_status == "not_started":
            # Hosted flows include liveness; a direct flow still needs our liveness step.
            pass
    _recompute(record)
    user.kyc_status = _user_status(record)
    audit(db, "kyc.webhook", entity_type="kyc", entity_id=record.id, target_user_id=user.id,
          metadata={"status": status})
    if record.status in ("approved", "rejected"):
        _after_decision(db, payments, email, user, record)
    return record


def _recompute(record: KycVerification) -> None:
    if record.identity_status == "rejected" or record.liveness_status == "rejected":
        record.status = "rejected"
    elif record.identity_status == "approved" and record.liveness_status == "approved":
        record.status = "approved"
    elif "in_review" in (record.identity_status, record.liveness_status):
        record.status = "in_review"
    else:
        record.status = "pending"


def _user_status(record: KycVerification) -> str:
    return {"approved": "approved", "rejected": "rejected", "in_review": "in_review", "pending": "in_progress"}.get(
        record.status, "in_progress")


def _after_decision(db: Session, payments: PaymentProvider, email: EmailProvider | None, user: User,
                    record: KycVerification) -> None:
    approved = record.status == "approved"
    notify(
        db, email, user, event_key=f"kyc:{record.id}:{record.status}", type_="kyc_result",
        title="Identity verification approved" if approved else "Identity verification not approved",
        body=("Your identity verification was approved. Your salary account is being set up." if approved
              else f"Your identity verification was not approved. {record.failure_reason or ''}".strip()),
        mandatory_email=True,
    )
    if approved:
        provision_collection_account(db, payments, user)


def provision_collection_account(db: Session, payments: PaymentProvider, user: User) -> CollectionAccount:
    if user.kyc_status != "approved":
        raise kyc_required("receive a salary collection account")
    existing = db.scalar(select(CollectionAccount).where(CollectionAccount.user_id == user.id))
    if existing and existing.status == "active":
        return existing
    reference = existing.provider_reference if existing else f"salary-{user.id.hex}"
    acct = existing or CollectionAccount(user_id=user.id, provider=payments.name, provider_reference=reference,
                                         status="pending")
    if existing is None:
        db.add(acct)
        db.flush()

    identity_type = identity_number = None
    record = latest_verification(db, user.id)
    if record and record.id_number_encrypted and record.id_type in ("bvn", "nin"):
        identity_type = "Bvn" if record.id_type == "bvn" else "Nin"
        identity_number = decrypt_pii(record.id_number_encrypted)

    from app.ports.payments import CollectionAccountRequest

    try:
        result = payments.create_collection_account(
            CollectionAccountRequest(
                reference=reference,
                customer_email=user.email,
                customer_name=f"{user.first_name} {user.last_name}",
                external_id=str(user.id),
                identity_type=identity_type,
                identity_number=identity_number,
            )
        )
        acct.provider = result.provider
        acct.provider_account_id = result.provider_account_id
        acct.account_number = result.account_number
        acct.account_name = result.account_name
        acct.bank_name = result.bank_name
        acct.bank_code = result.bank_code
        acct.status = result.status
        acct.failure_reason = None
    except PaymentError as exc:
        acct.status = "pending" if exc.uncertain else "failed"
        acct.failure_reason = "Provider unavailable, retry later" if exc.uncertain else str(exc)[:250]
    audit(db, "salary_account.provisioned", entity_type="collection_account", entity_id=acct.id,
          target_user_id=user.id, metadata={"status": acct.status, "provider": acct.provider})
    return acct
