"""Double-entry ledger. Balances are always derived from entries, never stored.

Account conventions (normal balance):
- asset     (provider settlement): balance = debits - credits
- liability (user salary, user wallets, payout clearing): balance = credits - debits

Movements:
- salary received:            Dr provider settlement      Cr user salary
- allocation to wallet:       Dr user salary             Cr user wallet
- beneficiary payout reserve: Dr user salary             Cr payout clearing
- beneficiary payout settled: Dr payout clearing         Cr provider settlement
- beneficiary payout failed:  Dr payout clearing         Cr user salary   (release)
- wallet -> salary:           Dr user wallet             Cr user salary
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.models import LedgerAccount, LedgerEntry, LedgerTransaction

PROVIDER_SETTLEMENT = "asset:provider_settlement"
PAYOUT_CLEARING = "liability:payout_clearing"


class LedgerImbalance(Exception):
    pass


@dataclass
class Posting:
    account: LedgerAccount
    debit: int = 0
    credit: int = 0


def _get_or_create(db: Session, code: str, name: str, type_: str, owner: uuid.UUID | None = None,
                  wallet_id: uuid.UUID | None = None) -> LedgerAccount:
    acct = db.scalar(select(LedgerAccount).where(LedgerAccount.code == code))
    if acct:
        return acct
    acct = LedgerAccount(code=code, name=name, type=type_, owner_user_id=owner, wallet_id=wallet_id)
    db.add(acct)
    db.flush()
    return acct


def provider_settlement_account(db: Session) -> LedgerAccount:
    return _get_or_create(db, PROVIDER_SETTLEMENT, "Provider settlement (funds held at payment partner)", "asset")


def payout_clearing_account(db: Session) -> LedgerAccount:
    return _get_or_create(db, PAYOUT_CLEARING, "Beneficiary payouts in transit", "liability")


def salary_account(db: Session, user_id: uuid.UUID) -> LedgerAccount:
    return _get_or_create(db, f"liability:user:{user_id}:salary", "User salary collection account", "liability", user_id)


def wallet_account(db: Session, user_id: uuid.UUID, wallet_id: uuid.UUID) -> LedgerAccount:
    return _get_or_create(
        db, f"liability:user:{user_id}:wallet:{wallet_id}", "User wallet", "liability", user_id, wallet_id
    )


def post(
    db: Session,
    *,
    kind: str,
    description: str,
    postings: list[Posting],
    transaction_id: uuid.UUID | None = None,
    reference: str | None = None,
    reverses_id: uuid.UUID | None = None,
) -> LedgerTransaction:
    debits = sum(p.debit for p in postings)
    credits = sum(p.credit for p in postings)
    if len(postings) < 2 or debits != credits or debits <= 0:
        raise LedgerImbalance(f"Unbalanced ledger transaction: debits={debits} credits={credits}")
    for p in postings:
        if p.debit < 0 or p.credit < 0 or (p.debit == 0) == (p.credit == 0):
            raise LedgerImbalance("Each posting must be a positive debit or a positive credit")
        if not isinstance(p.debit, int) or not isinstance(p.credit, int):
            raise LedgerImbalance("Ledger amounts must be integer kobo")
    lt = LedgerTransaction(
        reference=reference or f"LT-{uuid.uuid4().hex[:20].upper()}",
        kind=kind,
        description=description,
        transaction_id=transaction_id,
        reverses_id=reverses_id,
    )
    db.add(lt)
    db.flush()
    for p in postings:
        db.add(LedgerEntry(ledger_transaction_id=lt.id, ledger_account_id=p.account.id, debit_kobo=p.debit,
                           credit_kobo=p.credit))
    db.flush()
    return lt


def balance(db: Session, account: LedgerAccount) -> int:
    row = db.execute(
        select(
            func.coalesce(func.sum(LedgerEntry.debit_kobo), 0),
            func.coalesce(func.sum(LedgerEntry.credit_kobo), 0),
        ).where(LedgerEntry.ledger_account_id == account.id)
    ).one()
    debits, credits = int(row[0]), int(row[1])
    return debits - credits if account.type == "asset" else credits - debits


def salary_balance(db: Session, user_id: uuid.UUID) -> int:
    return balance(db, salary_account(db, user_id))


def wallet_balance(db: Session, user_id: uuid.UUID, wallet_id: uuid.UUID) -> int:
    return balance(db, wallet_account(db, user_id, wallet_id))


def lock_user_funds(db: Session, user_id: uuid.UUID) -> None:
    """Serialize money movements for one user by locking their salary ledger account row."""
    acct = salary_account(db, user_id)
    db.execute(select(LedgerAccount.id).where(LedgerAccount.id == acct.id).with_for_update())


def account_turnover(db: Session, account: LedgerAccount) -> tuple[int, int]:
    row = db.execute(
        select(
            func.coalesce(func.sum(LedgerEntry.debit_kobo), 0),
            func.coalesce(func.sum(LedgerEntry.credit_kobo), 0),
        ).where(LedgerEntry.ledger_account_id == account.id)
    ).one()
    return int(row[0]), int(row[1])


def reconcile(db: Session, user_id: uuid.UUID | None = None) -> dict:
    """Check that every ledger transaction balances and that assets equal liabilities."""
    per_tx = db.execute(
        select(
            LedgerEntry.ledger_transaction_id,
            func.sum(LedgerEntry.debit_kobo),
            func.sum(LedgerEntry.credit_kobo),
        ).group_by(LedgerEntry.ledger_transaction_id)
    ).all()
    unbalanced = [str(tx) for tx, d, c in per_tx if int(d) != int(c)]
    total_debits = int(db.scalar(select(func.coalesce(func.sum(LedgerEntry.debit_kobo), 0))) or 0)
    total_credits = int(db.scalar(select(func.coalesce(func.sum(LedgerEntry.credit_kobo), 0))) or 0)

    signed = case(
        (LedgerAccount.type == "asset", LedgerEntry.debit_kobo - LedgerEntry.credit_kobo),
        else_=LedgerEntry.credit_kobo - LedgerEntry.debit_kobo,
    )
    by_type = dict(
        db.execute(
            select(LedgerAccount.type, func.coalesce(func.sum(signed), 0))
            .join(LedgerEntry, LedgerEntry.ledger_account_id == LedgerAccount.id)
            .group_by(LedgerAccount.type)
        ).all()
    )
    assets = int(by_type.get("asset", 0))
    liabilities = int(by_type.get("liability", 0))

    result = {
        "balanced": not unbalanced and total_debits == total_credits and assets == liabilities,
        "ledger_transactions_checked": len(per_tx),
        "unbalanced_ledger_transactions": unbalanced,
        "total_debits_kobo": total_debits,
        "total_credits_kobo": total_credits,
        "assets_kobo": assets,
        "liabilities_kobo": liabilities,
    }
    if user_id is not None:
        salary = salary_balance(db, user_id)
        wallets = db.scalars(select(LedgerAccount).where(LedgerAccount.owner_user_id == user_id,
                                                         LedgerAccount.wallet_id.is_not(None))).all()
        result["user"] = {
            "salary_balance_kobo": salary,
            "wallet_balances_kobo": {str(w.wallet_id): balance(db, w) for w in wallets},
        }
    return result
