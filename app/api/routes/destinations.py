import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header
from sqlalchemy import func, select
from sqlalchemy.orm import Session as DbSession

from app.api.deps import email_dep, get_current_user, payments_dep
from app.api.routes.serializers import beneficiary_out, rule_out, txn_out, wallet_out
from app.core.errors import bad_request, conflict, not_found
from app.db.session import get_db
from app.models import Beneficiary, SplitRule, Transaction, User, Wallet
from app.ports.email import EmailProvider
from app.ports.payments import PaymentProvider
from app.schemas import (
    AccountLookupIn,
    BeneficiaryIn,
    BeneficiaryUpdateIn,
    WalletIn,
    WalletTransferIn,
    WalletUpdateIn,
)
from app.services import ledger
from app.services.audit import audit
from app.services.splits import move_wallet_to_salary

wallets = APIRouter(prefix="/wallets", tags=["Wallets"])
beneficiaries = APIRouter(prefix="/beneficiaries", tags=["Beneficiaries"])


def get_wallet(db, user, wallet_id: uuid.UUID) -> Wallet:
    w = db.get(Wallet, wallet_id)
    if w is None or w.user_id != user.id or w.deleted_at is not None:
        raise not_found("Wallet not found")
    return w


def get_beneficiary(db, user, bid: uuid.UUID) -> Beneficiary:
    b = db.get(Beneficiary, bid)
    if b is None or b.user_id != user.id or b.deleted_at is not None:
        raise not_found("Beneficiary not found")
    return b


def linked_rule(db, **kw) -> SplitRule | None:
    stmt = select(SplitRule).where(SplitRule.deleted_at.is_(None))
    for k, v in kw.items():
        stmt = stmt.where(getattr(SplitRule, k) == v)
    return db.scalar(stmt)


# ---------------------------------------------------------------- wallets


@wallets.post("", status_code=201)
def create_wallet(body: WalletIn, user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    w = Wallet(user_id=user.id, **body.model_dump())
    db.add(w)
    db.flush()
    ledger.wallet_account(db, user.id, w.id)
    audit(db, "wallet.created", actor_id=user.id, actor_role=user.role, entity_type="wallet", entity_id=w.id,
          target_user_id=user.id)
    db.commit()
    return wallet_out(w, 0)


@wallets.get("")
def list_wallets(user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    rows = db.scalars(select(Wallet).where(Wallet.user_id == user.id, Wallet.deleted_at.is_(None))
                      .order_by(Wallet.created_at)).all()
    return [wallet_out(w, ledger.wallet_balance(db, user.id, w.id)) for w in rows]


@wallets.get("/{wallet_id}")
def wallet_detail(wallet_id: uuid.UUID, user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    w = get_wallet(db, user, wallet_id)
    out = wallet_out(w, ledger.wallet_balance(db, user.id, w.id))
    allocated = db.scalar(select(func.coalesce(func.sum(Transaction.amount_kobo), 0)).where(
        Transaction.wallet_id == w.id, Transaction.type == "wallet_allocation", Transaction.status == "success")) or 0
    moved = db.scalar(select(func.coalesce(func.sum(Transaction.amount_kobo), 0)).where(
        Transaction.wallet_id == w.id, Transaction.type == "wallet_to_salary", Transaction.status == "success")) or 0
    pending = db.scalar(select(func.coalesce(func.sum(Transaction.amount_kobo), 0)).where(
        Transaction.wallet_id == w.id, Transaction.status.in_(["pending", "retrying"]))) or 0
    recent = db.scalars(select(Transaction).where(Transaction.wallet_id == w.id)
                        .order_by(Transaction.created_at.desc()).limit(10)).all()
    out.update({
        "total_allocated_kobo": int(allocated),
        "total_moved_to_salary_kobo": int(moved),
        "pending_kobo": int(pending),
        "linked_rule": rule_out(linked_rule(db, wallet_id=w.id)),
        "recent_activity": [txn_out(t) for t in recent],
    })
    return out


@wallets.patch("/{wallet_id}")
def update_wallet(wallet_id: uuid.UUID, body: WalletUpdateIn, user: User = Depends(get_current_user),
                  db: DbSession = Depends(get_db)):
    w = get_wallet(db, user, wallet_id)
    data = body.model_dump(exclude_unset=True)
    if data.pop("clear_target", False):
        w.target_amount_kobo = None
    for k, v in data.items():
        if v is not None:
            setattr(w, k, v)
    audit(db, "wallet.updated", actor_id=user.id, actor_role=user.role, entity_type="wallet", entity_id=w.id,
          target_user_id=user.id)
    db.commit()
    return wallet_out(w, ledger.wallet_balance(db, user.id, w.id))


@wallets.delete("/{wallet_id}")
def delete_wallet(wallet_id: uuid.UUID, user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    w = get_wallet(db, user, wallet_id)
    ledger.lock_user_funds(db, user.id)
    if ledger.wallet_balance(db, user.id, w.id) != 0:
        raise conflict("Move the wallet balance back to your salary account before deleting it", "wallet_not_empty")
    pending = db.scalar(select(func.count()).select_from(Transaction).where(
        Transaction.wallet_id == w.id, Transaction.status.in_(["pending", "retrying"])))
    if pending:
        raise conflict("Wallet has pending transactions", "wallet_pending")
    rule = linked_rule(db, wallet_id=w.id)
    if rule:
        raise conflict("Delete or move this wallet's split rule first", "wallet_has_rule", rule_id=str(rule.id))
    w.deleted_at = datetime.now(timezone.utc)
    audit(db, "wallet.deleted", actor_id=user.id, actor_role=user.role, entity_type="wallet", entity_id=w.id,
          target_user_id=user.id)
    db.commit()
    return {"message": "Wallet deleted"}


@wallets.post("/{wallet_id}/transfer-to-salary")
def wallet_to_salary(wallet_id: uuid.UUID, body: WalletTransferIn, user: User = Depends(get_current_user),
                     db: DbSession = Depends(get_db), email: EmailProvider = Depends(email_dep),
                     idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    w = get_wallet(db, user, wallet_id)
    txn = move_wallet_to_salary(db, email, user, w, body.amount_kobo, idempotency_key)
    db.commit()
    out = txn_out(txn)
    out["wallet_balance_kobo"] = ledger.wallet_balance(db, user.id, w.id)
    out["salary_balance_kobo"] = ledger.salary_balance(db, user.id)
    out["fee_kobo"] = 0
    return out


# ---------------------------------------------------------------- beneficiaries


def _lookup(payments: PaymentProvider, bank_code: str, account_number: str) -> str | None:
    try:
        res = payments.resolve_account(bank_code, account_number)
    except Exception:
        return None
    return res.account_name if res else None


@beneficiaries.post("/lookup")
def lookup(body: AccountLookupIn, user: User = Depends(get_current_user),
           payments: PaymentProvider = Depends(payments_dep)):
    name = _lookup(payments, body.bank_code, body.account_number)
    if not name:
        raise not_found("Account could not be resolved", "account_not_found")
    return {"bank_code": body.bank_code, "account_number": body.account_number, "account_name": name}


@beneficiaries.post("", status_code=201)
def create_beneficiary(body: BeneficiaryIn, user: User = Depends(get_current_user), db: DbSession = Depends(get_db),
                       payments: PaymentProvider = Depends(payments_dep)):
    name = _lookup(payments, body.bank_code, body.account_number)
    if name is None:
        raise bad_request("Account details could not be validated with the payment provider", "invalid_account")
    b = Beneficiary(user_id=user.id, account_name=name, **body.model_dump())
    db.add(b)
    db.flush()
    audit(db, "beneficiary.created", actor_id=user.id, actor_role=user.role, entity_type="beneficiary", entity_id=b.id,
          target_user_id=user.id)
    db.commit()
    return beneficiary_out(b)


@beneficiaries.get("")
def list_beneficiaries(user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    rows = db.scalars(select(Beneficiary).where(Beneficiary.user_id == user.id, Beneficiary.deleted_at.is_(None))
                      .order_by(Beneficiary.created_at)).all()
    return [beneficiary_out(b) for b in rows]


@beneficiaries.get("/{beneficiary_id}")
def beneficiary_detail(beneficiary_id: uuid.UUID, user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    b = get_beneficiary(db, user, beneficiary_id)
    out = beneficiary_out(b)
    recent = db.scalars(select(Transaction).where(Transaction.beneficiary_id == b.id)
                        .order_by(Transaction.created_at.desc()).limit(10)).all()
    out["linked_rule"] = rule_out(linked_rule(db, beneficiary_id=b.id))
    out["recent_transfers"] = [txn_out(t) for t in recent]
    return out


@beneficiaries.patch("/{beneficiary_id}")
def update_beneficiary(beneficiary_id: uuid.UUID, body: BeneficiaryUpdateIn, user: User = Depends(get_current_user),
                       db: DbSession = Depends(get_db), payments: PaymentProvider = Depends(payments_dep)):
    b = get_beneficiary(db, user, beneficiary_id)
    data = body.model_dump(exclude_unset=True)
    if "account_number" in data or "bank_code" in data:
        acct = data.get("account_number", b.account_number)
        code = data.get("bank_code", b.bank_code)
        name = _lookup(payments, code, acct)
        if name is None:
            raise bad_request("Account details could not be validated with the payment provider", "invalid_account")
        b.account_name = name
    for k, v in data.items():
        setattr(b, k, v)
    audit(db, "beneficiary.updated", actor_id=user.id, actor_role=user.role, entity_type="beneficiary", entity_id=b.id,
          target_user_id=user.id, metadata={"fields": sorted(data.keys())})
    db.commit()
    return beneficiary_out(b)


@beneficiaries.delete("/{beneficiary_id}")
def delete_beneficiary(beneficiary_id: uuid.UUID, user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    b = get_beneficiary(db, user, beneficiary_id)
    pending = db.scalar(select(func.count()).select_from(Transaction).where(
        Transaction.beneficiary_id == b.id, Transaction.status.in_(["pending", "retrying"])))
    if pending:
        raise conflict("Beneficiary has pending transfers", "beneficiary_pending")
    rule = linked_rule(db, beneficiary_id=b.id)
    if rule:
        raise conflict("Delete this beneficiary's split rule first", "beneficiary_has_rule", rule_id=str(rule.id))
    b.deleted_at = datetime.now(timezone.utc)
    audit(db, "beneficiary.deleted", actor_id=user.id, actor_role=user.role, entity_type="beneficiary", entity_id=b.id,
          target_user_id=user.id)
    db.commit()
    return {"message": "Beneficiary removed"}
