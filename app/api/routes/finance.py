import uuid
from datetime import date, datetime, time, timedelta, timezone

from fastapi import APIRouter, Depends, Header, Query, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session as DbSession

from app.api.deps import email_dep, get_current_user, payments_dep
from app.api.routes.serializers import (
    account_out,
    credit_out,
    expected_date,
    notification_out,
    rule_out,
    run_out,
    txn_out,
    wallet_out,
)
from app.core.errors import bad_request, not_found
from app.db.session import get_db
from app.models import (
    CollectionAccount,
    Notification,
    SalaryCredit,
    SplitAllocation,
    SplitRule,
    SplitRun,
    Transaction,
    User,
    Wallet,
)
from app.ports.email import EmailProvider
from app.ports.payments import PaymentProvider
from app.services import ledger
from app.services.documents import receipt_pdf, statement_csv, statement_pdf
from app.services.splits import preview_run_now, retry_transfer, run_now

splits = APIRouter(prefix="/splits", tags=["Splits"])
dashboard = APIRouter(tags=["Dashboard"])
txns = APIRouter(tags=["Transactions"])
notes = APIRouter(prefix="/notifications", tags=["Notifications"])


def _allocs(db, run_id):
    return db.scalars(select(SplitAllocation).where(SplitAllocation.split_run_id == run_id)
                      .order_by(SplitAllocation.priority, SplitAllocation.created_at)).all()


@splits.get("/preview")
def preview(user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    return preview_run_now(db, user)


@splits.post("/run-now")
def run_now_endpoint(user: User = Depends(get_current_user), db: DbSession = Depends(get_db),
                     payments: PaymentProvider = Depends(payments_dep), email: EmailProvider = Depends(email_dep),
                     idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    run = run_now(db, payments, email, user, idempotency_key)
    db.commit()
    return run_out(run, _allocs(db, run.id))


@splits.get("")
def list_runs(page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
              user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    stmt = select(SplitRun).where(SplitRun.user_id == user.id)
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = db.scalars(stmt.order_by(SplitRun.created_at.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    return {"items": [run_out(r) for r in rows], "page": page, "page_size": page_size, "total": total}


@splits.get("/{run_id}")
def run_detail(run_id: uuid.UUID, user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    r = db.get(SplitRun, run_id)
    if r is None or r.user_id != user.id:
        raise not_found("Split run not found")
    return run_out(r, _allocs(db, r.id))


def _parse_range(date_from: date | None, date_to: date | None):
    start = datetime.combine(date_from, time.min, tzinfo=timezone.utc) if date_from else None
    end = datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=timezone.utc) if date_to else None
    return start, end


def filtered_transactions(db, user_id, type_=None, status=None, wallet_id=None, beneficiary_id=None,
                          date_from=None, date_to=None, q=None):
    stmt = select(Transaction).where(Transaction.user_id == user_id)
    if type_:
        stmt = stmt.where(Transaction.type == type_)
    if status:
        stmt = stmt.where(Transaction.status == status)
    if wallet_id:
        stmt = stmt.where(Transaction.wallet_id == wallet_id)
    if beneficiary_id:
        stmt = stmt.where(Transaction.beneficiary_id == beneficiary_id)
    start, end = _parse_range(date_from, date_to)
    if start:
        stmt = stmt.where(Transaction.created_at >= start)
    if end:
        stmt = stmt.where(Transaction.created_at < end)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Transaction.description.ilike(like), Transaction.reference.ilike(like)))
    return stmt


@txns.get("/transactions")
def list_transactions(
    page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
    type: str | None = None, status: str | None = None,
    wallet_id: uuid.UUID | None = None, beneficiary_id: uuid.UUID | None = None,
    date_from: date | None = None, date_to: date | None = None, q: str | None = None,
    user: User = Depends(get_current_user), db: DbSession = Depends(get_db),
):
    stmt = filtered_transactions(db, user.id, type, status, wallet_id, beneficiary_id, date_from, date_to, q)
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = db.scalars(stmt.order_by(Transaction.created_at.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    return {"items": [txn_out(t) for t in rows], "page": page, "page_size": page_size, "total": total}


@txns.get("/statements")
def statement(format: str = Query("csv", pattern="^(csv|pdf)$"), date_from: date | None = None,
              date_to: date | None = None, user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    stmt = filtered_transactions(db, user.id, date_from=date_from, date_to=date_to)
    rows = db.scalars(stmt.order_by(Transaction.created_at)).all()
    period = f"{date_from or 'start'} to {date_to or 'today'}"
    if format == "csv":
        return Response(statement_csv(rows), media_type="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="paysplit-statement.csv"'})
    return Response(statement_pdf(user, rows, period), media_type="application/pdf",
                    headers={"Content-Disposition": 'attachment; filename="paysplit-statement.pdf"'})


def get_txn(db, user, txn_id) -> Transaction:
    t = db.get(Transaction, txn_id)
    if t is None or t.user_id != user.id:
        raise not_found("Transaction not found")
    return t


@txns.get("/transactions/{txn_id}")
def transaction_detail(txn_id: uuid.UUID, user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    t = get_txn(db, user, txn_id)
    out = txn_out(t)
    if t.split_allocation_id:
        a = db.get(SplitAllocation, t.split_allocation_id)
        out["split_rule_id"] = str(a.rule_id) if a and a.rule_id else None
    return out


@txns.get("/transactions/{txn_id}/receipt")
def receipt(txn_id: uuid.UUID, user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    t = get_txn(db, user, txn_id)
    if t.status != "success":
        raise bad_request("Receipts are available for successful transactions only", "receipt_unavailable")
    return Response(receipt_pdf(user, t), media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="receipt-{t.reference}.pdf"'})


@txns.post("/transactions/{txn_id}/retry")
def retry(txn_id: uuid.UUID, user: User = Depends(get_current_user), db: DbSession = Depends(get_db),
           payments: PaymentProvider = Depends(payments_dep), email: EmailProvider = Depends(email_dep)):
    t = get_txn(db, user, txn_id)
    t = retry_transfer(db, payments, email, t)
    db.commit()
    return txn_out(t)


@txns.get("/ledger/reconciliation")
def reconciliation(user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    return ledger.reconcile(db, user.id)


@txns.get("/salary-credits")
def salary_credits(user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    rows = db.scalars(select(SalaryCredit).where(SalaryCredit.user_id == user.id)
                      .order_by(SalaryCredit.confirmed_at.desc())).all()
    return [credit_out(c) for c in rows]


@dashboard.get("/dashboard")
def dashboard_view(user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    acct = db.scalar(select(CollectionAccount).where(CollectionAccount.user_id == user.id))
    salary_balance = ledger.salary_balance(db, user.id)
    credits = db.scalars(select(SalaryCredit).where(SalaryCredit.user_id == user.id)).all()
    confirmed = sum(c.amount_kobo for c in credits if c.status == "confirmed")
    allocated = db.scalar(select(func.coalesce(func.sum(Transaction.amount_kobo), 0)).where(
        Transaction.user_id == user.id, Transaction.status == "success",
        Transaction.type.in_(["wallet_allocation", "beneficiary_transfer"]))) or 0
    wallets = db.scalars(select(Wallet).where(Wallet.user_id == user.id, Wallet.deleted_at.is_(None))).all()
    wallet_items = [wallet_out(w, ledger.wallet_balance(db, user.id, w.id)) for w in wallets]
    runs = db.scalars(select(SplitRun).where(SplitRun.user_id == user.id).order_by(SplitRun.created_at.desc()).limit(5)).all()
    recent = db.scalars(select(Transaction).where(Transaction.user_id == user.id)
                        .order_by(Transaction.created_at.desc()).limit(10)).all()
    rules = db.scalars(select(SplitRule).where(SplitRule.user_id == user.id, SplitRule.deleted_at.is_(None))
                       .order_by(SplitRule.priority)).all()
    today = datetime.now(timezone.utc).date()
    nxt = expected_date(user.expected_salary_day, today)
    salary_awaited = False
    if user.expected_salary_day:
        month_start = datetime(today.year, today.month, 1, tzinfo=timezone.utc)
        got = any(c.confirmed_at >= month_start for c in credits)
        import calendar
        due_day = min(user.expected_salary_day, calendar.monthrange(today.year, today.month)[1])
        salary_awaited = (not got) and today.day >= due_day
    preview = preview_run_now(db, user)
    prompts = []
    if not user.country or not user.phone:
        prompts.append("Complete your profile (country and phone number).")
    if user.kyc_status != "approved":
        prompts.append("Complete identity verification to unlock salary account and splits.")
    elif acct is None or acct.status != "active":
        prompts.append("Your salary account is being provisioned.")
    if salary_awaited:
        prompts.append("Salary expected but not received yet.")
    return {
        "kyc_status": user.kyc_status,
        "salary_account": account_out(acct),
        "salary_balance_kobo": salary_balance,
        "confirmed_salary_total_kobo": confirmed,
        "total_allocated_kobo": int(allocated),
        "total_wallet_balance_kobo": sum(w["balance_kobo"] for w in wallet_items),
        "unallocated_salary_kobo": preview["available_kobo"],
        "expected_salary_day": user.expected_salary_day,
        "next_expected_salary_date": nxt,
        "next_expected_split_date": nxt,
        "expected_dates_are_estimates": True,
        "salary_awaited": salary_awaited,
        "run_now_available": preview["eligible"],
        "wallets": wallet_items,
        "split_rules": [rule_out(r) for r in rules],
        "recent_splits": [run_out(r) for r in runs],
        "recent_transactions": [txn_out(t) for t in recent],
        "prompts": prompts,
        "currency": "NGN",
    }


@notes.get("")
def list_notifications(user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    rows = db.scalars(select(Notification).where(Notification.user_id == user.id)
                      .order_by(Notification.created_at.desc()).limit(100)).all()
    return [notification_out(n) for n in rows]


@notes.post("/{notification_id}/read")
def mark_read(notification_id: uuid.UUID, user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    n = db.get(Notification, notification_id)
    if n is None or n.user_id != user.id:
        raise not_found("Notification not found")
    n.read_at = datetime.now(timezone.utc)
    db.commit()
    return notification_out(n)
