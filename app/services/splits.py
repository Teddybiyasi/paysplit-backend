"""Split engine, salary confirmation, transfers, retries and reconciliation.

This module depends only on ports (PaymentProvider, EmailProvider) and never imports a vendor adapter.
"""

import logging
import secrets
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import bad_request, conflict, forbidden, kyc_required, not_found
from app.models import (
    AdminPayIn,
    Beneficiary,
    CollectionAccount,
    SalaryCredit,
    SplitAllocation,
    SplitRule,
    SplitRun,
    Transaction,
    User,
    Wallet,
    WebhookEvent,
)
from app.ports.email import EmailProvider
from app.ports.payments import PaymentError, PaymentProvider, PaymentWebhookEvent, TransferRequest
from app.services import ledger
from app.services.audit import audit
from app.services.notifications import format_naira, notify

logger = logging.getLogger(__name__)


def ref(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(8).upper()}"


def is_verified(user: User) -> bool:
    return user.kyc_status == "approved"


def requested_amount(rule: SplitRule, base_kobo: int) -> int:
    """Fixed rules request their amount; percentage rules use the ORIGINAL confirmed salary as base.
    Percentages are stored in basis points and rounded down (floor) to whole kobo."""
    if rule.allocation_type == "fixed":
        return int(rule.amount_kobo or 0)
    return (int(base_kobo) * int(rule.percentage_bps or 0)) // 10_000


def active_rules(db: Session, user_id: uuid.UUID) -> list[SplitRule]:
    rules = db.scalars(
        select(SplitRule).where(
            SplitRule.user_id == user_id, SplitRule.status == "active", SplitRule.deleted_at.is_(None)
        )
    ).all()
    return sorted(rules, key=lambda r: (r.priority, r.created_at, str(r.id)))


def plan_allocations(rules: list[SplitRule], base_kobo: int, available_kobo: int) -> list[dict]:
    """Pure planning function: returns the decision for each rule in priority order."""
    remaining = available_kobo
    plan = []
    for rule in rules:
        req = requested_amount(rule, base_kobo)
        if req <= 0:
            plan.append({"rule": rule, "requested": req, "available_before": remaining, "status": "skipped",
                         "reason": "zero_amount"})
            continue
        if req > remaining:
            plan.append({"rule": rule, "requested": req, "available_before": remaining, "status": "skipped",
                         "reason": "insufficient_funds"})
            continue
        plan.append({"rule": rule, "requested": req, "available_before": remaining, "status": "execute",
                     "reason": None})
        remaining -= req
    return plan


# --------------------------------------------------------------------------- salary credits


def find_collection_account(db: Session, event: PaymentWebhookEvent) -> CollectionAccount | None:
    if event.account_reference:
        acct = db.scalar(select(CollectionAccount).where(CollectionAccount.provider_reference == event.account_reference))
        if acct:
            return acct
    if event.account_number:
        return db.scalar(select(CollectionAccount).where(CollectionAccount.account_number == event.account_number))
    return None


def confirm_salary_credit(
    db: Session,
    payments: PaymentProvider,
    email: EmailProvider | None,
    *,
    account: CollectionAccount,
    provider_reference: str,
    amount_kobo: int,
    source: str = "provider",
    sender_name: str | None = None,
    trigger: str = "automatic",
    admin_id: uuid.UUID | None = None,
) -> tuple[SalaryCredit, SplitRun | None, bool]:
    """Record a confirmed salary pay-in exactly once and run the automatic split.

    Returns (credit, run, created). A duplicate provider reference returns the existing credit.
    """
    if amount_kobo <= 0:
        raise bad_request("Salary amount must be positive", "invalid_amount")
    user = db.get(User, account.user_id)
    ledger.lock_user_funds(db, user.id)

    existing = db.scalar(
        select(SalaryCredit).where(
            SalaryCredit.provider == account.provider, SalaryCredit.provider_reference == provider_reference
        )
    )
    if existing:
        run = db.scalar(
            select(SplitRun).where(SplitRun.salary_credit_id == existing.id, SplitRun.trigger.in_(["automatic", "admin"]))
        )
        return existing, run, False

    credit = SalaryCredit(
        user_id=user.id,
        collection_account_id=account.id,
        provider=account.provider,
        provider_reference=provider_reference,
        amount_kobo=amount_kobo,
        source=source,
        sender_name=sender_name,
    )
    db.add(credit)
    db.flush()

    txn = Transaction(
        user_id=user.id,
        reference=ref("TXN"),
        type="salary_received",
        status="success",
        amount_kobo=amount_kobo,
        description="Salary received" if source == "provider" else "Test salary pay-in (admin)",
        source_label=sender_name or "Employer",
        destination_label=f"Salary account {account.account_number or ''}".strip(),
        salary_credit_id=credit.id,
        provider=account.provider,
        provider_reference=provider_reference,
        completed_at=datetime.now(timezone.utc),
    )
    db.add(txn)
    db.flush()
    credit.transaction_id = txn.id

    ledger.post(
        db,
        kind="salary_received",
        description=f"Salary credit {provider_reference}",
        transaction_id=txn.id,
        postings=[
            ledger.Posting(ledger.provider_settlement_account(db), debit=amount_kobo),
            ledger.Posting(ledger.salary_account(db, user.id), credit=amount_kobo),
        ],
    )
    audit(db, "salary.confirmed", actor_id=admin_id, actor_role="admin" if admin_id else None,
          entity_type="salary_credit", entity_id=credit.id, target_user_id=user.id,
          metadata={"amount_kobo": amount_kobo, "source": source, "provider_reference": provider_reference})
    notify(db, email, user, event_key=f"salary:{credit.id}", type_="salary_received", title="Salary received",
           body=f"{format_naira(amount_kobo)} was received into your salary account.")

    run = execute_split(
        db, payments, email, user=user, trigger=trigger, salary_credit=credit,
        idempotency_key=f"auto:{credit.id}", admin_id=admin_id,
    )
    return credit, run, True


# --------------------------------------------------------------------------- split execution


def unallocated_salary(db: Session, user_id: uuid.UUID) -> tuple[int, list[SalaryCredit]]:
    """Funds available to split = min(salary ledger balance, sum of unallocated portions of confirmed credits).
    Pending beneficiary payouts have already left the salary balance, so they cannot be re-allocated."""
    credits = db.scalars(
        select(SalaryCredit)
        .where(SalaryCredit.user_id == user_id, SalaryCredit.status == "confirmed")
        .order_by(SalaryCredit.confirmed_at, SalaryCredit.created_at)
    ).all()
    unalloc = sum(c.amount_kobo - c.allocated_kobo for c in credits)
    bal = ledger.salary_balance(db, user_id)
    return max(0, min(bal, unalloc)), list(credits)


def execute_split(
    db: Session,
    payments: PaymentProvider,
    email: EmailProvider | None,
    *,
    user: User,
    trigger: str,
    salary_credit: SalaryCredit | None,
    idempotency_key: str,
    admin_id: uuid.UUID | None = None,
) -> SplitRun | None:
    ledger.lock_user_funds(db, user.id)
    existing = db.scalar(
        select(SplitRun).where(SplitRun.user_id == user.id, SplitRun.idempotency_key == idempotency_key)
    )
    if existing:
        return existing

    if salary_credit is not None:
        base = salary_credit.amount_kobo
        available = salary_credit.amount_kobo - salary_credit.allocated_kobo
        available = min(available, max(0, ledger.salary_balance(db, user.id)))
    else:
        available, credits = unallocated_salary(db, user.id)
        open_credits = [c for c in credits if c.amount_kobo - c.allocated_kobo > 0]
        # Percentage base: the original confirmed salary of the oldest credit that still has funds.
        base = open_credits[0].amount_kobo if open_credits else 0

    run = SplitRun(
        user_id=user.id,
        reference=ref("SPL"),
        trigger=trigger,
        salary_credit_id=salary_credit.id if salary_credit else None,
        idempotency_key=idempotency_key,
        base_amount_kobo=base,
        status="pending",
        initiated_by_admin_id=admin_id,
    )
    db.add(run)
    db.flush()

    rules = active_rules(db, user.id) if is_verified(user) else []
    plan = plan_allocations(rules, base, available)
    remaining_pool = available
    consumed_total = 0
    pending_transfers: list[tuple[SplitAllocation, Transaction, Beneficiary]] = []

    for item in plan:
        rule: SplitRule = item["rule"]
        wallet = db.get(Wallet, rule.wallet_id) if rule.wallet_id else None
        beneficiary = db.get(Beneficiary, rule.beneficiary_id) if rule.beneficiary_id else None
        dest_name = wallet.name if wallet else (beneficiary.name if beneficiary else "Unknown")
        alloc = SplitAllocation(
            split_run_id=run.id,
            user_id=user.id,
            rule_id=rule.id,
            rule_name=rule.name,
            destination_type=rule.destination_type,
            wallet_id=rule.wallet_id,
            beneficiary_id=rule.beneficiary_id,
            destination_name=dest_name,
            priority=rule.priority,
            allocation_type=rule.allocation_type,
            requested_kobo=item["requested"],
            available_before_kobo=item["available_before"],
            status="skipped",
        )
        db.add(alloc)
        db.flush()

        skip_reason = item["reason"]
        if skip_reason is None and wallet is not None and wallet.deleted_at is not None:
            skip_reason = "destination_removed"
        if skip_reason is None and beneficiary is not None and beneficiary.deleted_at is not None:
            skip_reason = "destination_removed"
        if skip_reason is None and beneficiary is not None and item["requested"] > get_settings().verified_max_transfer_kobo:
            skip_reason = "limit_exceeded"
        if skip_reason is not None:
            alloc.status = "skipped"
            alloc.skip_reason = skip_reason
            continue

        amount = item["requested"]
        if wallet is not None:
            txn = Transaction(
                user_id=user.id, reference=ref("TXN"), type="wallet_allocation", status="success", amount_kobo=amount,
                description=f"Allocation to wallet {wallet.name}", source_label="Salary account",
                destination_label=wallet.name, wallet_id=wallet.id, split_run_id=run.id, split_allocation_id=alloc.id,
                salary_credit_id=salary_credit.id if salary_credit else None, completed_at=datetime.now(timezone.utc),
            )
            db.add(txn)
            db.flush()
            ledger.post(
                db, kind="wallet_allocation", description=txn.description, transaction_id=txn.id,
                postings=[
                    ledger.Posting(ledger.salary_account(db, user.id), debit=amount),
                    ledger.Posting(ledger.wallet_account(db, user.id, wallet.id), credit=amount),
                ],
            )
            alloc.status = "success"
            alloc.allocated_kobo = amount
            alloc.transaction_id = txn.id
        else:
            txn = Transaction(
                user_id=user.id, reference=ref("TXN"), type="beneficiary_transfer", status="pending",
                amount_kobo=amount, description=f"Transfer to {beneficiary.name}", source_label="Salary account",
                destination_label=f"{beneficiary.name} ({beneficiary.bank_name})",
                beneficiary_id=beneficiary.id, split_run_id=run.id, split_allocation_id=alloc.id,
                salary_credit_id=salary_credit.id if salary_credit else None, provider=payments.name,
            )
            db.add(txn)
            db.flush()
            txn.provider_reference = f"pst-{txn.id.hex}"
            # Reserve the funds: they leave the salary balance while the payout is in flight.
            ledger.post(
                db, kind="beneficiary_payout_reserved", description=txn.description, transaction_id=txn.id,
                postings=[
                    ledger.Posting(ledger.salary_account(db, user.id), debit=amount),
                    ledger.Posting(ledger.payout_clearing_account(db), credit=amount),
                ],
            )
            alloc.status = "pending"
            alloc.allocated_kobo = amount
            alloc.transaction_id = txn.id
            pending_transfers.append((alloc, txn, beneficiary))

        remaining_pool -= amount
        consumed_total += amount

    _consume_credits(db, user.id, salary_credit, consumed_total)
    db.flush()

    for alloc, txn, beneficiary in pending_transfers:
        _dispatch_transfer(db, payments, email, txn, beneficiary)

    recompute_run(db, run)
    audit(db, "split.executed", actor_id=admin_id or user.id, actor_role="admin" if admin_id else "user",
          entity_type="split_run", entity_id=run.id, target_user_id=user.id,
          metadata={"trigger": trigger, "status": run.status, "allocated_kobo": run.allocated_kobo})
    _notify_run(db, email, user, run)
    return run


def _consume_credits(db: Session, user_id: uuid.UUID, salary_credit: SalaryCredit | None, amount: int) -> None:
    if amount <= 0:
        return
    if salary_credit is not None:
        salary_credit.allocated_kobo += amount
        return
    credits = db.scalars(
        select(SalaryCredit)
        .where(SalaryCredit.user_id == user_id, SalaryCredit.status == "confirmed")
        .order_by(SalaryCredit.confirmed_at, SalaryCredit.created_at)
    ).all()
    left = amount
    for c in credits:
        free = c.amount_kobo - c.allocated_kobo
        take = min(free, left)
        c.allocated_kobo += take
        left -= take
        if left == 0:
            break


def _release_credits(db: Session, txn: Transaction, amount: int) -> None:
    """Return funds of a failed payout to the unallocated pool so a later Run Now can use them."""
    if txn.salary_credit_id:
        c = db.get(SalaryCredit, txn.salary_credit_id)
        c.allocated_kobo = max(0, c.allocated_kobo - amount)
        return
    credits = db.scalars(
        select(SalaryCredit)
        .where(SalaryCredit.user_id == txn.user_id, SalaryCredit.allocated_kobo > 0)
        .order_by(SalaryCredit.confirmed_at.desc())
    ).all()
    left = amount
    for c in credits:
        give = min(c.allocated_kobo, left)
        c.allocated_kobo -= give
        left -= give
        if left == 0:
            break


def _dispatch_transfer(db: Session, payments: PaymentProvider, email: EmailProvider | None, txn: Transaction,
                       beneficiary: Beneficiary) -> None:
    txn.attempts += 1
    request = TransferRequest(
        reference=txn.provider_reference,
        idempotency_key=txn.provider_reference,
        amount_kobo=txn.amount_kobo,
        bank_code=beneficiary.bank_code,
        account_number=beneficiary.account_number,
        account_name=beneficiary.account_name,
        narration=beneficiary.narration or f"PaySplit {txn.reference}",
    )
    try:
        result = payments.transfer(request)
    except PaymentError as exc:
        # Unknown outcome: keep funds reserved and reconcile before any retry.
        txn.status = "pending"
        txn.failure_reason = "Awaiting provider confirmation" if exc.uncertain else str(exc)
        return
    txn.fee_kobo = result.fee_kobo or 0
    if result.status == "success":
        settle_transfer_success(db, email, txn)
    elif result.status in ("failed", "reversed"):
        fail_transfer(db, email, txn, result.failure_reason or "Transfer failed")
    else:
        txn.status = "pending"


def settle_transfer_success(db: Session, email: EmailProvider | None, txn: Transaction) -> None:
    if txn.status in ("success",):
        return
    if txn.status in ("failed", "reversed"):
        return  # final states do not regress; a late success is surfaced by reconciliation
    ledger.post(
        db, kind="beneficiary_payout_settled", description=txn.description, transaction_id=txn.id,
        postings=[
            ledger.Posting(ledger.payout_clearing_account(db), debit=txn.amount_kobo),
            ledger.Posting(ledger.provider_settlement_account(db), credit=txn.amount_kobo),
        ],
    )
    txn.status = "success"
    txn.failure_reason = None
    txn.completed_at = datetime.now(timezone.utc)
    if txn.split_allocation_id:
        alloc = db.get(SplitAllocation, txn.split_allocation_id)
        alloc.status = "success"
    user = db.get(User, txn.user_id)
    notify(db, email, user, event_key=f"receipt:{txn.id}", type_="transfer_receipt",
           title="Transfer receipt",
           body=f"{format_naira(txn.amount_kobo)} was sent to {txn.destination_label}. Reference {txn.reference}.")
    audit(db, "transfer.succeeded", entity_type="transaction", entity_id=txn.id, target_user_id=txn.user_id,
          metadata={"amount_kobo": txn.amount_kobo})
    _refresh_run_for_txn(db, email, txn)


def fail_transfer(db: Session, email: EmailProvider | None, txn: Transaction, reason: str, reversed_: bool = False) -> None:
    if txn.status in ("failed", "reversed"):
        return
    was_settled = txn.status == "success"
    if was_settled and not reversed_:
        return
    if was_settled and reversed_:
        # Money came back from the receiving bank: provider settlement -> salary.
        ledger.post(
            db, kind="beneficiary_payout_reversed", description=f"Reversal of {txn.reference}", transaction_id=txn.id,
            postings=[
                ledger.Posting(ledger.provider_settlement_account(db), debit=txn.amount_kobo),
                ledger.Posting(ledger.salary_account(db, txn.user_id), credit=txn.amount_kobo),
            ],
        )
    else:
        ledger.post(
            db, kind="beneficiary_payout_released", description=f"Release of {txn.reference}", transaction_id=txn.id,
            postings=[
                ledger.Posting(ledger.payout_clearing_account(db), debit=txn.amount_kobo),
                ledger.Posting(ledger.salary_account(db, txn.user_id), credit=txn.amount_kobo),
            ],
        )
    _release_credits(db, txn, txn.amount_kobo)
    txn.status = "reversed" if reversed_ else "failed"
    txn.failure_reason = reason
    txn.completed_at = datetime.now(timezone.utc)
    if txn.split_allocation_id:
        alloc = db.get(SplitAllocation, txn.split_allocation_id)
        alloc.status = "failed"
        alloc.allocated_kobo = 0
        alloc.skip_reason = "transfer_reversed" if reversed_ else "transfer_failed"
    user = db.get(User, txn.user_id)
    notify(db, email, user, event_key=f"transfer-failed:{txn.id}:{txn.status}", type_="transfer_failed",
           title="Transfer failed", mandatory_email=True,
           body=f"Your transfer of {format_naira(txn.amount_kobo)} to {txn.destination_label} {txn.status}: {reason}. "
                "The funds are back in your salary account.")
    audit(db, f"transfer.{txn.status}", entity_type="transaction", entity_id=txn.id, target_user_id=txn.user_id,
          metadata={"reason": reason})
    _refresh_run_for_txn(db, email, txn)


def _refresh_run_for_txn(db: Session, email: EmailProvider | None, txn: Transaction) -> None:
    if txn.split_run_id:
        run = db.get(SplitRun, txn.split_run_id)
        before = run.status
        recompute_run(db, run)
        if before == "pending" and run.status != "pending":
            _notify_run(db, email, db.get(User, run.user_id), run)


def recompute_run(db: Session, run: SplitRun) -> None:
    db.flush()
    allocs = db.scalars(select(SplitAllocation).where(SplitAllocation.split_run_id == run.id)).all()
    success = [a for a in allocs if a.status == "success"]
    pending = [a for a in allocs if a.status in ("pending", "retrying")]
    not_ok = [a for a in allocs if a.status in ("failed", "skipped")]
    run.wallet_allocated_kobo = sum(a.allocated_kobo for a in success if a.destination_type == "wallet")
    run.beneficiary_allocated_kobo = sum(a.allocated_kobo for a in success if a.destination_type == "beneficiary")
    run.allocated_kobo = run.wallet_allocated_kobo + run.beneficiary_allocated_kobo
    committed = sum(a.allocated_kobo for a in pending)
    run.remaining_kobo = max(0, ledger.salary_balance(db, run.user_id))
    if pending:
        run.status = "pending"
    elif not allocs:
        run.status = "successful" if run.base_amount_kobo >= 0 else "failed"
    elif not not_ok:
        run.status = "successful"
    elif success:
        run.status = "partially_completed"
    else:
        run.status = "failed"
    run.updated_at = datetime.now(timezone.utc)
    _ = committed


def _notify_run(db: Session, email: EmailProvider | None, user: User, run: SplitRun) -> None:
    if run.status == "pending":
        return
    label = {"successful": "completed", "partially_completed": "partially completed", "failed": "failed"}.get(
        run.status, run.status)
    skipped = db.scalars(
        select(SplitAllocation).where(SplitAllocation.split_run_id == run.id,
                                      SplitAllocation.skip_reason == "insufficient_funds")
    ).all()
    extra = f" {len(skipped)} rule(s) were skipped because of insufficient funds." if skipped else ""
    notify(db, email, user, event_key=f"split:{run.id}:{run.status}", type_="split_executed",
           title=f"Salary split {label}",
           body=f"Your {run.trigger} split {run.reference} {label}. Allocated {format_naira(run.allocated_kobo)}; "
                f"salary balance {format_naira(run.remaining_kobo)}.{extra}")


# --------------------------------------------------------------------------- manual run


def run_now(db: Session, payments: PaymentProvider, email: EmailProvider | None, user: User,
            idempotency_key: str | None) -> SplitRun:
    if not is_verified(user):
        raise kyc_required("run a split")
    ledger.lock_user_funds(db, user.id)
    key = f"manual:{idempotency_key}" if idempotency_key else None
    if key:
        existing = db.scalar(select(SplitRun).where(SplitRun.user_id == user.id, SplitRun.idempotency_key == key))
        if existing:
            return existing
    available, _ = unallocated_salary(db, user.id)
    if available <= 0:
        raise conflict("There is no unallocated salary available to split.", "nothing_to_split")
    return execute_split(db, payments, email, user=user, trigger="manual",
                         salary_credit=None, idempotency_key=key or f"manual:{uuid.uuid4()}")


def preview_run_now(db: Session, user: User) -> dict:
    available, credits = unallocated_salary(db, user.id)
    open_credits = [c for c in credits if c.amount_kobo - c.allocated_kobo > 0]
    base = open_credits[0].amount_kobo if open_credits else 0
    rules = active_rules(db, user.id)
    plan = plan_allocations(rules, base, available)
    items = []
    total = 0
    for p in plan:
        rule = p["rule"]
        executes = p["status"] == "execute"
        if executes:
            total += p["requested"]
        items.append({
            "rule_id": str(rule.id), "rule_name": rule.name, "priority": rule.priority,
            "destination_type": rule.destination_type, "allocation_type": rule.allocation_type,
            "requested_kobo": p["requested"], "available_before_kobo": p["available_before"],
            "will_execute": executes, "skip_reason": p["reason"],
        })
    return {
        "eligible": is_verified(user) and available > 0,
        "kyc_status": user.kyc_status,
        "available_kobo": available,
        "percentage_base_kobo": base,
        "planned_allocation_kobo": total,
        "expected_remaining_kobo": available - total,
        "rules": items,
    }


# --------------------------------------------------------------------------- retries & reconciliation


def retry_transfer(db: Session, payments: PaymentProvider, email: EmailProvider | None, txn: Transaction) -> Transaction:
    """Retry a failed/pending beneficiary transfer without ever paying twice.

    - pending/uncertain: ask the provider first; only re-send with the SAME idempotency reference if unknown.
    - failed: funds were released, so reserve them again if still available, then send with a new reference.
    """
    if txn.type != "beneficiary_transfer":
        raise bad_request("Only beneficiary transfers can be retried", "not_retryable")
    ledger.lock_user_funds(db, txn.user_id)
    db.refresh(txn)
    beneficiary = db.get(Beneficiary, txn.beneficiary_id)
    max_attempts = get_settings().transfer_max_attempts

    if txn.status == "success":
        return txn
    if txn.status in ("pending", "retrying"):
        try:
            result = payments.verify_transaction(txn.provider_reference)
        except PaymentError:
            return txn
        if result.status == "success":
            settle_transfer_success(db, email, txn)
            return txn
        if result.status in ("failed", "reversed") and result.failure_reason != "not_found":
            fail_transfer(db, email, txn, result.failure_reason or "Transfer failed", result.status == "reversed")
            return txn
        if result.failure_reason == "not_found":
            txn.status = "retrying"
            _dispatch_transfer(db, payments, email, txn, beneficiary)  # same reference => provider-side idempotent
        return txn

    if txn.status in ("failed", "reversed"):
        if txn.attempts >= max_attempts:
            raise conflict("Maximum retry attempts reached", "retry_limit")
        if beneficiary is None or beneficiary.deleted_at is not None:
            raise conflict("Beneficiary no longer exists", "beneficiary_removed")
        available, _ = unallocated_salary(db, txn.user_id)
        if available < txn.amount_kobo:
            raise conflict("Insufficient unallocated salary to retry this transfer", "insufficient_funds")
        ledger.post(
            db, kind="beneficiary_payout_reserved", description=f"Retry reserve {txn.reference}", transaction_id=txn.id,
            postings=[
                ledger.Posting(ledger.salary_account(db, txn.user_id), debit=txn.amount_kobo),
                ledger.Posting(ledger.payout_clearing_account(db), credit=txn.amount_kobo),
            ],
        )
        _consume_credits(db, txn.user_id, db.get(SalaryCredit, txn.salary_credit_id) if txn.salary_credit_id else None,
                         txn.amount_kobo)
        txn.status = "retrying"
        txn.provider_reference = f"pst-{txn.id.hex}-r{txn.attempts + 1}"
        if txn.split_allocation_id:
            alloc = db.get(SplitAllocation, txn.split_allocation_id)
            alloc.status = "retrying"
            alloc.allocated_kobo = txn.amount_kobo
        _dispatch_transfer(db, payments, email, txn, beneficiary)
        audit(db, "transfer.retried", entity_type="transaction", entity_id=txn.id, target_user_id=txn.user_id,
              metadata={"attempt": txn.attempts})
        _refresh_run_for_txn(db, email, txn)
    return txn


def reconcile_pending_transfers(db: Session, payments: PaymentProvider, email: EmailProvider | None) -> int:
    txns = db.scalars(
        select(Transaction).where(Transaction.type == "beneficiary_transfer",
                                  Transaction.status.in_(["pending", "retrying"]))
    ).all()
    changed = 0
    for txn in txns:
        ledger.lock_user_funds(db, txn.user_id)
        try:
            result = payments.verify_transaction(txn.provider_reference)
        except PaymentError:
            continue
        if result.status == "success":
            settle_transfer_success(db, email, txn)
            changed += 1
        elif result.status == "reversed":
            fail_transfer(db, email, txn, result.failure_reason or "Transfer reversed", True)
            changed += 1
        elif result.status == "failed" and result.failure_reason != "not_found":
            fail_transfer(db, email, txn, result.failure_reason or "Transfer failed")
            changed += 1
    return changed


def retry_failed_transfers(db: Session, payments: PaymentProvider, email: EmailProvider | None) -> int:
    txns = db.scalars(
        select(Transaction).where(Transaction.type == "beneficiary_transfer", Transaction.status == "failed",
                                  Transaction.attempts < get_settings().transfer_max_attempts)
    ).all()
    n = 0
    for txn in txns:
        try:
            retry_transfer(db, payments, email, txn)
            n += 1
        except Exception:
            continue
    return n


def process_missed_splits(db: Session, payments: PaymentProvider, email: EmailProvider | None) -> int:
    """Missed-run handling: confirmed salary credits that never got an automatic split run."""
    credits = db.scalars(select(SalaryCredit).where(SalaryCredit.status == "confirmed")).all()
    n = 0
    for credit in credits:
        run = db.scalar(select(SplitRun).where(SplitRun.idempotency_key == f"auto:{credit.id}"))
        if run is None:
            user = db.get(User, credit.user_id)
            execute_split(db, payments, email, user=user, trigger="automatic", salary_credit=credit,
                          idempotency_key=f"auto:{credit.id}")
            n += 1
    return n


# --------------------------------------------------------------------------- webhooks


def record_webhook_event(db: Session, provider: str, event_id: str, event_type: str, payload: dict | None) -> bool:
    """Returns False if the event was already recorded (duplicate delivery)."""
    if not event_id:
        return True
    exists = db.scalar(select(WebhookEvent).where(WebhookEvent.provider == provider, WebhookEvent.event_id == event_id))
    if exists:
        return False
    try:
        with db.begin_nested():
            db.add(WebhookEvent(provider=provider, event_id=event_id, event_type=event_type, payload=payload,
                                processed_at=datetime.now(timezone.utc)))
            db.flush()
    except IntegrityError:
        return False
    return True


def apply_payment_webhook(db: Session, payments: PaymentProvider, email: EmailProvider | None,
                          event: PaymentWebhookEvent) -> dict:
    fresh = record_webhook_event(db, payments.name, event.event_id, str(event.raw.get("type")), event.raw)
    if not fresh:
        return {"status": "duplicate_ignored"}
    if event.kind == "salary_credit":
        account = find_collection_account(db, event)
        if account is None:
            return {"status": "unknown_account"}
        # An admin test pay-in may be waiting for provider confirmation.
        pending_admin = db.scalar(
            select(AdminPayIn).where(AdminPayIn.user_id == account.user_id, AdminPayIn.status == "pending",
                                     AdminPayIn.amount_kobo == event.amount_kobo).order_by(AdminPayIn.created_at)
        )
        credit, run, created = confirm_salary_credit(
            db, payments, email, account=account, provider_reference=event.provider_reference,
            amount_kobo=int(event.amount_kobo or 0), source="admin_test" if pending_admin else "provider",
            sender_name=event.sender_name, trigger="admin" if pending_admin else "automatic",
            admin_id=pending_admin.admin_id if pending_admin else None,
        )
        if pending_admin and created:
            pending_admin.status = "confirmed"
            pending_admin.salary_credit_id = credit.id
            pending_admin.split_run_id = run.id if run else None
            pending_admin.provider_reference = event.provider_reference
        return {"status": "processed" if created else "duplicate_ignored", "salary_credit_id": str(credit.id)}
    if event.kind == "transfer_update":
        txn = db.scalar(select(Transaction).where(Transaction.provider_reference == event.provider_reference,
                                                  Transaction.type == "beneficiary_transfer"))
        if txn is None:
            return {"status": "unknown_transfer"}
        ledger.lock_user_funds(db, txn.user_id)
        if event.status == "success":
            settle_transfer_success(db, email, txn)
        elif event.status == "failed":
            fail_transfer(db, email, txn, event.failure_reason or "Transfer failed")
        elif event.status == "reversed":
            fail_transfer(db, email, txn, event.failure_reason or "Transfer reversed", True)
        return {"status": "processed", "transaction_id": str(txn.id)}
    return {"status": "ignored"}


# --------------------------------------------------------------------------- wallet -> salary


def move_wallet_to_salary(db: Session, email: EmailProvider | None, user: User, wallet: Wallet, amount_kobo: int,
                         idempotency_key: str | None) -> Transaction:
    if not is_verified(user):
        raise kyc_required("move money from a wallet")
    if amount_kobo <= 0:
        raise bad_request("Amount must be positive", "invalid_amount")
    ledger.lock_user_funds(db, user.id)
    if idempotency_key:
        existing = db.scalar(select(Transaction).where(Transaction.user_id == user.id,
                                                      Transaction.idempotency_key == f"w2s:{idempotency_key}"))
        if existing:
            return existing
    available = ledger.wallet_balance(db, user.id, wallet.id)
    if amount_kobo > available:
        raise bad_request("Amount exceeds the wallet's available balance", "insufficient_wallet_balance",
                          available_kobo=available)
    txn = Transaction(
        user_id=user.id, reference=ref("TXN"), type="wallet_to_salary", status="success", amount_kobo=amount_kobo,
        description=f"Moved from wallet {wallet.name} to salary account", source_label=wallet.name,
        destination_label="Salary account", wallet_id=wallet.id,
        idempotency_key=f"w2s:{idempotency_key}" if idempotency_key else None,
        completed_at=datetime.now(timezone.utc),
    )
    db.add(txn)
    db.flush()
    ledger.post(
        db, kind="wallet_to_salary", description=txn.description, transaction_id=txn.id,
        postings=[
            ledger.Posting(ledger.wallet_account(db, user.id, wallet.id), debit=amount_kobo),
            ledger.Posting(ledger.salary_account(db, user.id), credit=amount_kobo),
        ],
    )
    audit(db, "wallet.moved_to_salary", actor_id=user.id, actor_role=user.role, entity_type="wallet",
          entity_id=wallet.id, target_user_id=user.id, metadata={"amount_kobo": amount_kobo})
    return txn


_ = forbidden
