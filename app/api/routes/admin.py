import uuid
from datetime import date

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session as DbSession

from app.api.deps import auth_rate_limit, client_ip, email_dep, get_admin, payments_dep
from app.api.routes.finance import _allocs, _parse_range
from app.api.routes.serializers import (
    account_out,
    beneficiary_out,
    credit_out,
    rule_out,
    run_out,
    txn_out,
    user_out,
    wallet_out,
)
from app.core.errors import bad_request, not_found
from app.db.session import get_db
from app.models import (
    AdminPayIn,
    AuditLog,
    Beneficiary,
    CollectionAccount,
    SalaryCredit,
    SplitRule,
    SplitRun,
    Transaction,
    User,
    Wallet,
)
from app.ports.email import EmailProvider
from app.ports.payments import PaymentProvider
from app.schemas import AdminPayInIn, ChangePasswordIn, EmailIn, LoginIn, ProfileUpdateIn, RefreshIn, ResetPasswordIn
from app.services import auth as auth_service
from app.services import ledger
from app.services.audit import audit
from app.services.splits import confirm_salary_credit, ref

router = APIRouter(prefix="/admin", tags=["Admin"])


@router.post("/auth/login", dependencies=[Depends(auth_rate_limit)])
def admin_login(body: LoginIn, request: Request, db: DbSession = Depends(get_db),
                email: EmailProvider = Depends(email_dep)):
    tokens = auth_service.login(db, email, email=body.email, password=body.password, role="admin",
                                user_agent=request.headers.get("user-agent"), ip=client_ip(request))
    db.commit()
    return tokens


@router.post("/auth/refresh")
def admin_refresh(body: RefreshIn, request: Request, db: DbSession = Depends(get_db)):
    tokens = auth_service.refresh(db, body.refresh_token, request.headers.get("user-agent"), client_ip(request))
    db.commit()
    return tokens


@router.post("/auth/forgot-password", dependencies=[Depends(auth_rate_limit)])
def admin_forgot(body: EmailIn, db: DbSession = Depends(get_db), email: EmailProvider = Depends(email_dep)):
    auth_service.forgot_password(db, email, body.email, role="admin")
    db.commit()
    return {"message": "If the admin account exists, a password reset email has been sent."}


@router.post("/auth/reset-password", dependencies=[Depends(auth_rate_limit)])
def admin_reset(body: ResetPasswordIn, db: DbSession = Depends(get_db)):
    auth_service.reset_password(db, body.token, body.new_password)
    db.commit()
    return {"message": "Password reset"}


@router.get("/me")
def admin_me(admin: User = Depends(get_admin)):
    return user_out(admin)


@router.patch("/me")
def admin_update(body: ProfileUpdateIn, admin: User = Depends(get_admin), db: DbSession = Depends(get_db)):
    data = body.model_dump(exclude_unset=True, include={"first_name", "last_name", "phone"})
    for k, v in data.items():
        setattr(admin, k, v)
    audit(db, "admin.profile_updated", actor_id=admin.id, actor_role="admin", entity_type="user", entity_id=admin.id,
          metadata={"fields": sorted(data.keys())})
    db.commit()
    return user_out(admin)


@router.post("/me/change-password")
def admin_change_password(body: ChangePasswordIn, admin: User = Depends(get_admin), db: DbSession = Depends(get_db)):
    auth_service.change_password(db, admin, body.current_password, body.new_password, None)
    db.commit()
    return {"message": "Password changed. Please sign in again."}


def _account(db, user_id):
    return db.scalar(select(CollectionAccount).where(CollectionAccount.user_id == user_id))


def _eligible(user: User, acct: CollectionAccount | None) -> tuple[bool, str | None]:
    if user.kyc_status != "approved":
        return False, "User is not KYC verified"
    if acct is None or acct.status != "active":
        return False, "User has no active salary account"
    return True, None


@router.get("/overview")
def overview(admin: User = Depends(get_admin), db: DbSession = Depends(get_db)):
    total = db.scalar(select(func.count()).select_from(User).where(User.role == "user")) or 0
    verified = db.scalar(select(func.count()).select_from(User).where(User.role == "user",
                                                                     User.kyc_status == "approved")) or 0
    salary = db.scalar(select(func.coalesce(func.sum(SalaryCredit.amount_kobo), 0)).where(
        SalaryCredit.status == "confirmed")) or 0
    return {"total_users": total, "verified_users": verified, "unverified_users": total - verified,
            "total_confirmed_salary_kobo": int(salary)}


@router.get("/users")
def list_users(q: str | None = None, kyc_status: str | None = None, page: int = Query(1, ge=1),
               page_size: int = Query(20, ge=1, le=100), admin: User = Depends(get_admin),
               db: DbSession = Depends(get_db)):
    stmt = select(User).where(User.role == "user")
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(User.email.ilike(like), User.first_name.ilike(like), User.last_name.ilike(like)))
    if kyc_status:
        stmt = stmt.where(User.kyc_status == kyc_status)
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = db.scalars(stmt.order_by(User.created_at.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    items = []
    for u in rows:
        acct = _account(db, u.id)
        ok, reason = _eligible(u, acct)
        confirmed = db.scalar(select(func.coalesce(func.sum(SalaryCredit.amount_kobo), 0)).where(
            SalaryCredit.user_id == u.id, SalaryCredit.status == "confirmed")) or 0
        items.append({**user_out(u), "salary_account_status": acct.status if acct else "not_provisioned",
                      "eligible_for_test_pay_in": ok, "ineligible_reason": reason,
                      "confirmed_salary_kobo": int(confirmed)})
    return {"items": items, "page": page, "page_size": page_size, "total": total}


def _get_user(db, user_id) -> User:
    u = db.get(User, user_id)
    if u is None or u.role != "user":
        raise not_found("User not found")
    return u


@router.get("/users/{user_id}")
def user_detail(user_id: uuid.UUID, admin: User = Depends(get_admin), db: DbSession = Depends(get_db)):
    u = _get_user(db, user_id)
    acct = _account(db, u.id)
    ok, reason = _eligible(u, acct)
    credits = db.scalars(select(SalaryCredit).where(SalaryCredit.user_id == u.id)
                         .order_by(SalaryCredit.confirmed_at.desc())).all()
    wallets = db.scalars(select(Wallet).where(Wallet.user_id == u.id)).all()
    bens = db.scalars(select(Beneficiary).where(Beneficiary.user_id == u.id)).all()
    rules = db.scalars(select(SplitRule).where(SplitRule.user_id == u.id).order_by(SplitRule.priority)).all()
    runs = db.scalars(select(SplitRun).where(SplitRun.user_id == u.id).order_by(SplitRun.created_at.desc())).all()
    audit(db, "admin.view_user", actor_id=admin.id, actor_role="admin", entity_type="user", entity_id=u.id,
          target_user_id=u.id)
    db.commit()
    return {
        "user": user_out(u),
        "eligible_for_test_pay_in": ok,
        "ineligible_reason": reason,
        "salary_account": account_out(acct),
        "salary_balance_kobo": ledger.salary_balance(db, u.id),
        "salary_transactions": [credit_out(c) for c in credits],
        "wallets": [{**wallet_out(w, ledger.wallet_balance(db, u.id, w.id)), "deleted": w.deleted_at is not None}
                    for w in wallets],
        "beneficiaries": [{**beneficiary_out(b), "deleted": b.deleted_at is not None} for b in bens],
        "split_rules": [{**rule_out(r), "deleted": r.deleted_at is not None} for r in rules],
        "split_runs": [run_out(r, _allocs(db, r.id)) for r in runs],
    }


@router.get("/salary-transactions")
def salary_transactions(user_id: uuid.UUID | None = None, status: str | None = None, source: str | None = None,
                        q: str | None = None, date_from: date | None = None, date_to: date | None = None,
                        page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
                        admin: User = Depends(get_admin), db: DbSession = Depends(get_db)):
    stmt = select(SalaryCredit)
    if user_id:
        stmt = stmt.where(SalaryCredit.user_id == user_id)
    if status:
        stmt = stmt.where(SalaryCredit.status == status)
    if source:
        stmt = stmt.where(SalaryCredit.source == source)
    if q:
        stmt = stmt.where(SalaryCredit.provider_reference.ilike(f"%{q}%"))
    start, end = _parse_range(date_from, date_to)
    if start:
        stmt = stmt.where(SalaryCredit.confirmed_at >= start)
    if end:
        stmt = stmt.where(SalaryCredit.confirmed_at < end)
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = db.scalars(stmt.order_by(SalaryCredit.confirmed_at.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    return {"items": [credit_out(c) for c in rows], "page": page, "page_size": page_size, "total": total}


@router.get("/salary-transactions/{credit_id}")
def salary_transaction_detail(credit_id: uuid.UUID, admin: User = Depends(get_admin), db: DbSession = Depends(get_db)):
    c = db.get(SalaryCredit, credit_id)
    if c is None:
        raise not_found("Salary transaction not found")
    runs = db.scalars(select(SplitRun).where(SplitRun.salary_credit_id == c.id)).all()
    return {**credit_out(c), "split_runs": [run_out(r, _allocs(db, r.id)) for r in runs]}


@router.get("/split-runs")
def split_runs(user_id: uuid.UUID | None = None, trigger: str | None = None, page: int = Query(1, ge=1),
               page_size: int = Query(20, ge=1, le=100), admin: User = Depends(get_admin),
               db: DbSession = Depends(get_db)):
    stmt = select(SplitRun)
    if user_id:
        stmt = stmt.where(SplitRun.user_id == user_id)
    if trigger:
        stmt = stmt.where(SplitRun.trigger == trigger)
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = db.scalars(stmt.order_by(SplitRun.created_at.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    return {"items": [run_out(r) for r in rows], "page": page, "page_size": page_size, "total": total}


@router.get("/split-runs/{run_id}")
def split_run_detail(run_id: uuid.UUID, admin: User = Depends(get_admin), db: DbSession = Depends(get_db)):
    r = db.get(SplitRun, run_id)
    if r is None:
        raise not_found("Split run not found")
    return run_out(r, _allocs(db, r.id))


def _payin_out(db, p: AdminPayIn) -> dict:
    run = db.get(SplitRun, p.split_run_id) if p.split_run_id else None
    return {
        "id": str(p.id), "admin_id": str(p.admin_id), "user_id": str(p.user_id), "amount_kobo": p.amount_kobo,
        "provider": p.provider, "provider_reference": p.provider_reference, "status": p.status,
        "salary_credit_id": str(p.salary_credit_id) if p.salary_credit_id else None,
        "split_run": run_out(run, _allocs(db, run.id)) if run else None,
        "created_at": p.created_at,
    }


@router.post("/pay-ins", status_code=201)
def admin_pay_in(body: AdminPayInIn, admin: User = Depends(get_admin), db: DbSession = Depends(get_db),
                 payments: PaymentProvider = Depends(payments_dep), email: EmailProvider = Depends(email_dep)):
    u = _get_user(db, body.user_id)
    acct = _account(db, u.id)
    ok, reason = _eligible(u, acct)
    if not ok:
        raise bad_request(f"User is not eligible for a test salary pay-in: {reason}", "user_not_eligible")
    reference = ref("ADMINPAYIN")
    result = payments.pay_in(acct.provider_reference, body.amount_kobo, reference)
    record = AdminPayIn(admin_id=admin.id, user_id=u.id, amount_kobo=body.amount_kobo, provider=payments.name,
                        provider_reference=result.provider_reference, status="pending")
    db.add(record)
    db.flush()
    response_extra = {}
    if result.status == "success":
        credit, run, _ = confirm_salary_credit(
            db, payments, email, account=acct, provider_reference=result.provider_reference,
            amount_kobo=body.amount_kobo, source="admin_test", sender_name="Admin test pay-in",
            trigger="admin", admin_id=admin.id,
        )
        record.status = "confirmed"
        record.salary_credit_id = credit.id
        record.split_run_id = run.id if run else None
    else:
        response_extra = {k: v for k, v in (result.raw or {}).items() if k in ("account_number", "bank_name",
                                                                              "instruction")}
    audit(db, "admin.test_pay_in", actor_id=admin.id, actor_role="admin", entity_type="admin_pay_in",
          entity_id=record.id, target_user_id=u.id,
          metadata={"amount_kobo": body.amount_kobo, "status": record.status, "provider": payments.name})
    db.commit()
    return {**_payin_out(db, record), **response_extra}


@router.get("/pay-ins")
def list_pay_ins(user_id: uuid.UUID | None = None, admin: User = Depends(get_admin), db: DbSession = Depends(get_db)):
    stmt = select(AdminPayIn)
    if user_id:
        stmt = stmt.where(AdminPayIn.user_id == user_id)
    rows = db.scalars(stmt.order_by(AdminPayIn.created_at.desc()).limit(200)).all()
    return [_payin_out(db, p) for p in rows]


@router.get("/pay-ins/{pay_in_id}")
def pay_in_detail(pay_in_id: uuid.UUID, admin: User = Depends(get_admin), db: DbSession = Depends(get_db)):
    p = db.get(AdminPayIn, pay_in_id)
    if p is None:
        raise not_found("Pay-in not found")
    return _payin_out(db, p)


@router.get("/audit-logs")
def audit_logs(action: str | None = None, user_id: uuid.UUID | None = None, page: int = Query(1, ge=1),
               page_size: int = Query(50, ge=1, le=200), admin: User = Depends(get_admin),
               db: DbSession = Depends(get_db)):
    stmt = select(AuditLog)
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if user_id:
        stmt = stmt.where(or_(AuditLog.actor_user_id == user_id, AuditLog.target_user_id == user_id))
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = db.scalars(stmt.order_by(AuditLog.created_at.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    return {"items": [{"id": str(a.id), "action": a.action, "actor_user_id": str(a.actor_user_id) if a.actor_user_id else None,
                       "actor_role": a.actor_role, "entity_type": a.entity_type, "entity_id": a.entity_id,
                       "target_user_id": str(a.target_user_id) if a.target_user_id else None,
                       "metadata": a.metadata_json, "created_at": a.created_at} for a in rows],
            "page": page, "page_size": page_size, "total": total}


@router.get("/ledger/reconciliation")
def admin_reconciliation(admin: User = Depends(get_admin), db: DbSession = Depends(get_db)):
    return ledger.reconcile(db)


@router.get("/transactions")
def admin_transactions(user_id: uuid.UUID | None = None, status: str | None = None,
                       admin: User = Depends(get_admin), db: DbSession = Depends(get_db)):
    stmt = select(Transaction)
    if user_id:
        stmt = stmt.where(Transaction.user_id == user_id)
    if status:
        stmt = stmt.where(Transaction.status == status)
    rows = db.scalars(stmt.order_by(Transaction.created_at.desc()).limit(200)).all()
    return [txn_out(t) for t in rows]
