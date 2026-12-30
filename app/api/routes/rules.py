import uuid
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as DbSession

from app.api.deps import get_current_user
from app.api.routes.destinations import get_beneficiary, get_wallet
from app.api.routes.serializers import allocation_out, rule_out
from app.core.errors import bad_request, conflict, kyc_required, not_found
from app.db.session import get_db
from app.models import SplitAllocation, SplitRule, User
from app.schemas import RuleIn, RuleUpdateIn
from app.services.audit import audit

router = APIRouter(prefix="/split-rules", tags=["Split rules"])


def to_bps(pct: Decimal) -> int:
    bps = int((pct * 100).to_integral_value())
    if bps < 1 or bps > 10000:
        raise bad_request("Percentage must be between 0.01 and 100", "invalid_percentage")
    return bps


def get_rule(db, user, rule_id: uuid.UUID) -> SplitRule:
    r = db.get(SplitRule, rule_id)
    if r is None or r.user_id != user.id or r.deleted_at is not None:
        raise not_found("Split rule not found")
    return r


def check_destination_free(db, user, destination_type: str, destination_id: uuid.UUID, exclude: uuid.UUID | None = None):
    if destination_type == "wallet":
        get_wallet(db, user, destination_id)
        stmt = select(SplitRule).where(SplitRule.wallet_id == destination_id, SplitRule.deleted_at.is_(None))
    else:
        get_beneficiary(db, user, destination_id)
        stmt = select(SplitRule).where(SplitRule.beneficiary_id == destination_id, SplitRule.deleted_at.is_(None))
    existing = db.scalar(stmt)
    if existing and existing.id != exclude:
        raise conflict("This destination already has a split rule. Reconfigure the existing rule instead.",
                       "destination_has_rule", rule_id=str(existing.id))


@router.post("", status_code=201)
def create_rule(body: RuleIn, user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    check_destination_free(db, user, body.destination_type, body.destination_id)
    rule = SplitRule(
        user_id=user.id, name=body.name, destination_type=body.destination_type,
        wallet_id=body.destination_id if body.destination_type == "wallet" else None,
        beneficiary_id=body.destination_id if body.destination_type == "beneficiary" else None,
        allocation_type=body.allocation_type,
        amount_kobo=body.amount_kobo if body.allocation_type == "fixed" else None,
        percentage_bps=to_bps(body.percentage) if body.allocation_type == "percentage" else None,
        priority=body.priority, status="draft",
    )
    db.add(rule)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise conflict("This destination already has a split rule", "destination_has_rule")
    audit(db, "rule.created", actor_id=user.id, actor_role=user.role, entity_type="split_rule", entity_id=rule.id,
          target_user_id=user.id)
    db.commit()
    return rule_out(rule)


@router.get("")
def list_rules(status: str | None = Query(default=None, pattern="^(draft|active|paused)$"),
               user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    stmt = select(SplitRule).where(SplitRule.user_id == user.id, SplitRule.deleted_at.is_(None))
    if status:
        stmt = stmt.where(SplitRule.status == status)
    rows = db.scalars(stmt.order_by(SplitRule.priority, SplitRule.created_at)).all()
    return [rule_out(r) for r in rows]


@router.get("/{rule_id}")
def rule_detail(rule_id: uuid.UUID, user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    r = get_rule(db, user, rule_id)
    out = rule_out(r)
    hist = db.scalars(select(SplitAllocation).where(SplitAllocation.rule_id == r.id)
                      .order_by(SplitAllocation.created_at.desc()).limit(20)).all()
    out["execution_history"] = [allocation_out(a) for a in hist]
    out["executable"] = r.status == "active" and user.kyc_status == "approved"
    return out


@router.patch("/{rule_id}")
def update_rule(rule_id: uuid.UUID, body: RuleUpdateIn, user: User = Depends(get_current_user),
                db: DbSession = Depends(get_db)):
    r = get_rule(db, user, rule_id)
    data = body.model_dump(exclude_unset=True)
    if "destination_type" in data or "destination_id" in data:
        dtype = data.get("destination_type") or r.destination_type
        did = data.get("destination_id") or (r.wallet_id or r.beneficiary_id)
        check_destination_free(db, user, dtype, did, exclude=r.id)
        r.destination_type = dtype
        r.wallet_id = did if dtype == "wallet" else None
        r.beneficiary_id = did if dtype == "beneficiary" else None
    atype = data.get("allocation_type") or r.allocation_type
    if "allocation_type" in data or "amount_kobo" in data or "percentage" in data:
        if atype == "fixed":
            amount = data.get("amount_kobo", r.amount_kobo if r.allocation_type == "fixed" else None)
            if amount is None:
                raise bad_request("Fixed rules require amount_kobo", "invalid_allocation")
            r.allocation_type, r.amount_kobo, r.percentage_bps = "fixed", amount, None
        else:
            if data.get("percentage") is not None:
                bps = to_bps(Decimal(str(data["percentage"])))
            elif r.allocation_type == "percentage":
                bps = r.percentage_bps
            else:
                raise bad_request("Percentage rules require percentage", "invalid_allocation")
            r.allocation_type, r.amount_kobo, r.percentage_bps = "percentage", None, bps
    if data.get("name"):
        r.name = data["name"]
    if data.get("priority"):
        r.priority = data["priority"]
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise conflict("This destination already has a split rule", "destination_has_rule")
    audit(db, "rule.updated", actor_id=user.id, actor_role=user.role, entity_type="split_rule", entity_id=r.id,
          target_user_id=user.id, metadata={"fields": sorted(data.keys())})
    db.commit()
    return rule_out(r)


def _set_status(db, user, rule_id, status):
    r = get_rule(db, user, rule_id)
    if status == "active" and user.kyc_status != "approved":
        raise kyc_required("activate split rules")
    r.status = status
    audit(db, f"rule.{status}", actor_id=user.id, actor_role=user.role, entity_type="split_rule", entity_id=r.id,
          target_user_id=user.id)
    db.commit()
    return rule_out(r)


@router.post("/{rule_id}/activate")
def activate(rule_id: uuid.UUID, user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    return _set_status(db, user, rule_id, "active")


@router.post("/{rule_id}/resume")
def resume(rule_id: uuid.UUID, user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    return _set_status(db, user, rule_id, "active")


@router.post("/{rule_id}/pause")
def pause(rule_id: uuid.UUID, user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    return _set_status(db, user, rule_id, "paused")


@router.delete("/{rule_id}")
def delete_rule(rule_id: uuid.UUID, user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    r = get_rule(db, user, rule_id)
    r.deleted_at = datetime.now(timezone.utc)
    audit(db, "rule.deleted", actor_id=user.id, actor_role=user.role, entity_type="split_rule", entity_id=r.id,
          target_user_id=user.id)
    db.commit()
    return {"message": "Split rule deleted"}
