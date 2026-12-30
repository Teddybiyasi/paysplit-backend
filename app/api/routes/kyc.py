from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session as DbSession

from app.api.deps import email_dep, get_current_user, payments_dep, router_dep
from app.api.routes.serializers import account_out, kyc_out
from app.core.errors import not_found
from app.db.session import get_db
from app.models import CollectionAccount, User
from app.ports.email import EmailProvider
from app.ports.payments import PaymentProvider
from app.ports.region import RegionRouter
from app.schemas import ExpectedDateIn, KycStartIn, LivenessIn
from app.services import kyc as kyc_service
from sqlalchemy import select

router = APIRouter(prefix="/kyc", tags=["KYC"])
accounts = APIRouter(prefix="/salary-account", tags=["Salary account"])


def _account(db, user):
    return db.scalar(select(CollectionAccount).where(CollectionAccount.user_id == user.id))


@router.post("/start", status_code=201)
def start(body: KycStartIn, user: User = Depends(get_current_user), db: DbSession = Depends(get_db),
          rr: RegionRouter = Depends(router_dep)):
    rec = kyc_service.start_kyc(db, rr, user, body.id_type, body.id_number,
                                body.date_of_birth.isoformat() if body.date_of_birth else None)
    db.commit()
    return kyc_out(rec, user)


@router.post("/liveness")
def liveness(body: LivenessIn, user: User = Depends(get_current_user), db: DbSession = Depends(get_db),
             rr: RegionRouter = Depends(router_dep), payments: PaymentProvider = Depends(payments_dep),
             email: EmailProvider = Depends(email_dep)):
    rec = kyc_service.submit_liveness(db, rr, payments, email, user, body.image_base64)
    db.commit()
    out = kyc_out(rec, user)
    out["salary_account"] = account_out(_account(db, user))
    return out


@router.get("/status")
def status(user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    return kyc_out(kyc_service.latest_verification(db, user.id), user)


@accounts.get("")
def get_account(user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    from app.services import ledger

    acct = _account(db, user)
    if acct is None:
        return {"status": "not_provisioned", "kyc_status": user.kyc_status,
                "next_step": "Complete KYC to receive your dedicated salary account" if user.kyc_status != "approved"
                else "Provision your salary account"}
    out = account_out(acct)
    out["balance_kobo"] = ledger.salary_balance(db, user.id)
    out["expected_salary_day"] = user.expected_salary_day
    return out


@accounts.post("/provision")
def provision(user: User = Depends(get_current_user), db: DbSession = Depends(get_db),
              payments: PaymentProvider = Depends(payments_dep)):
    acct = kyc_service.provision_collection_account(db, payments, user)
    db.commit()
    return account_out(acct)


_ = not_found


@accounts.put("/expected-salary-date")
def set_expected_date(body: ExpectedDateIn, user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    from app.api.routes.serializers import expected_date
    from datetime import datetime, timezone
    from app.services.audit import audit

    user.expected_salary_day = body.expected_salary_day
    audit(db, "salary_account.expected_date_updated", actor_id=user.id, actor_role=user.role, entity_type="user",
          entity_id=user.id, metadata={"expected_salary_day": body.expected_salary_day})
    db.commit()
    nxt = expected_date(user.expected_salary_day, datetime.now(timezone.utc).date())
    return {"expected_salary_day": user.expected_salary_day, "next_expected_salary_date": nxt,
            "next_expected_split_date": nxt, "note": "Expected dates are estimates and never trigger a split."}
