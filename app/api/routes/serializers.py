import calendar
from datetime import date

from app.core.security import mask_account_number
from app.models import (
    Beneficiary,
    CollectionAccount,
    KycVerification,
    Notification,
    SalaryCredit,
    SplitAllocation,
    SplitRule,
    SplitRun,
    Transaction,
    User,
    Wallet,
)


def user_out(u: User) -> dict:
    return {
        "id": str(u.id), "email": u.email, "first_name": u.first_name, "last_name": u.last_name,
        "phone": u.phone, "country": u.country, "role": u.role,
        "email_verified": u.email_verified_at is not None, "kyc_status": u.kyc_status,
        "expected_salary_day": u.expected_salary_day,
        "notify_email": u.notify_email, "notify_in_app": u.notify_in_app,
        "created_at": u.created_at,
    }


def kyc_out(k: KycVerification | None, user: User) -> dict:
    if k is None:
        return {"status": "not_started", "kyc_status": user.kyc_status, "next_step": "Start KYC with BVN or NIN"}
    nxt = None
    if k.status == "approved":
        nxt = None
    elif k.identity_status != "approved":
        nxt = "Submit your NIN or BVN" if k.identity_status == "rejected" else "Wait for identity check"
    elif k.liveness_status != "approved":
        nxt = "Complete the liveness check"
    return {
        "id": str(k.id), "provider": k.provider, "region": k.region, "id_type": k.id_type,
        "id_number_masked": k.id_number_masked, "reference": k.provider_reference,
        "identity_status": k.identity_status, "liveness_status": k.liveness_status, "status": k.status,
        "kyc_status": user.kyc_status, "failure_reason": k.failure_reason, "next_step": nxt,
        "updated_at": k.updated_at,
    }


def account_out(a: CollectionAccount | None) -> dict | None:
    if a is None:
        return None
    return {
        "id": str(a.id), "status": a.status, "account_number": a.account_number, "account_name": a.account_name,
        "bank_name": a.bank_name, "bank_code": a.bank_code, "currency": a.currency, "provider": a.provider,
        "failure_reason": a.failure_reason,
    }


def rule_out(r: SplitRule | None) -> dict | None:
    if r is None:
        return None
    return {
        "id": str(r.id), "name": r.name, "destination_type": r.destination_type,
        "destination_id": str(r.wallet_id or r.beneficiary_id),
        "allocation_type": r.allocation_type, "amount_kobo": r.amount_kobo,
        "percentage": (f"{r.percentage_bps // 100}.{r.percentage_bps % 100:02d}" if r.percentage_bps is not None else None),
        "percentage_bps": r.percentage_bps, "priority": r.priority, "status": r.status,
        "created_at": r.created_at, "updated_at": r.updated_at,
    }


def wallet_out(w: Wallet, balance: int) -> dict:
    progress = None
    if w.target_amount_kobo:
        progress = min(10000, (balance * 10000) // w.target_amount_kobo)
    return {
        "id": str(w.id), "name": w.name, "category": w.category, "description": w.description,
        "target_amount_kobo": w.target_amount_kobo, "currency": w.currency, "balance_kobo": balance,
        "target_progress_bps": progress, "created_at": w.created_at,
    }


def beneficiary_out(b: Beneficiary, reveal: bool = False) -> dict:
    return {
        "id": str(b.id), "name": b.name, "category": b.category, "bank_name": b.bank_name, "bank_code": b.bank_code,
        "account_number": b.account_number if reveal else mask_account_number(b.account_number),
        "account_name": b.account_name, "narration": b.narration, "created_at": b.created_at,
    }


def txn_out(t: Transaction) -> dict:
    return {
        "id": str(t.id), "reference": t.reference, "type": t.type, "status": t.status,
        "amount_kobo": t.amount_kobo, "fee_kobo": t.fee_kobo, "currency": t.currency, "description": t.description,
        "source": t.source_label, "destination": t.destination_label,
        "wallet_id": str(t.wallet_id) if t.wallet_id else None,
        "beneficiary_id": str(t.beneficiary_id) if t.beneficiary_id else None,
        "split_run_id": str(t.split_run_id) if t.split_run_id else None,
        "salary_credit_id": str(t.salary_credit_id) if t.salary_credit_id else None,
        "provider": t.provider, "provider_reference": t.provider_reference, "failure_reason": t.failure_reason,
        "attempts": t.attempts, "created_at": t.created_at, "completed_at": t.completed_at,
        "receipt_available": t.status == "success",
    }


def allocation_out(a: SplitAllocation) -> dict:
    return {
        "id": str(a.id), "rule_id": str(a.rule_id) if a.rule_id else None, "rule_name": a.rule_name,
        "destination_type": a.destination_type, "destination_name": a.destination_name,
        "wallet_id": str(a.wallet_id) if a.wallet_id else None,
        "beneficiary_id": str(a.beneficiary_id) if a.beneficiary_id else None,
        "priority": a.priority, "allocation_type": a.allocation_type, "requested_kobo": a.requested_kobo,
        "allocated_kobo": a.allocated_kobo, "available_before_kobo": a.available_before_kobo,
        "status": a.status, "skip_reason": a.skip_reason,
        "transaction_id": str(a.transaction_id) if a.transaction_id else None,
    }


def run_out(r: SplitRun, allocations: list[SplitAllocation] | None = None) -> dict:
    out = {
        "id": str(r.id), "reference": r.reference, "trigger": r.trigger, "user_id": str(r.user_id),
        "salary_credit_id": str(r.salary_credit_id) if r.salary_credit_id else None,
        "salary_amount_kobo": r.base_amount_kobo, "allocated_kobo": r.allocated_kobo,
        "wallet_allocated_kobo": r.wallet_allocated_kobo, "beneficiary_allocated_kobo": r.beneficiary_allocated_kobo,
        "remaining_salary_kobo": r.remaining_kobo, "status": r.status, "created_at": r.created_at,
    }
    if allocations is not None:
        out["allocations"] = [allocation_out(a) for a in allocations]
    return out


def credit_out(c: SalaryCredit) -> dict:
    return {
        "id": str(c.id), "user_id": str(c.user_id), "amount_kobo": c.amount_kobo,
        "allocated_kobo": c.allocated_kobo, "unallocated_kobo": c.amount_kobo - c.allocated_kobo,
        "currency": c.currency, "status": c.status, "source": c.source, "provider": c.provider,
        "provider_reference": c.provider_reference, "sender_name": c.sender_name, "confirmed_at": c.confirmed_at,
        "transaction_id": str(c.transaction_id) if c.transaction_id else None,
    }


def notification_out(n: Notification) -> dict:
    return {"id": str(n.id), "type": n.type, "title": n.title, "body": n.body, "read": n.read_at is not None,
            "created_at": n.created_at}


def expected_date(day: int | None, today: date) -> date | None:
    """Next occurrence of `day` on or after today; clamps to the last day of short months."""
    if not day:
        return None
    y, m = today.year, today.month
    d = min(day, calendar.monthrange(y, m)[1])
    candidate = date(y, m, d)
    if candidate < today:
        m += 1
        if m == 13:
            m, y = 1, y + 1
        candidate = date(y, m, min(day, calendar.monthrange(y, m)[1]))
    return candidate
