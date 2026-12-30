import re

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session as DbSession

from app.api.deps import auth_rate_limit, client_ip, email_dep, get_current_session, get_current_user
from app.api.routes.serializers import user_out
from app.core.errors import bad_request
from app.db.session import get_db
from app.models import Session as UserSession, User
from app.ports.email import EmailProvider
from app.schemas import (
    ChangePasswordIn,
    EmailIn,
    LoginIn,
    ProfileUpdateIn,
    RefreshIn,
    ResetPasswordIn,
    SignupIn,
    TokenIn,
)
from app.services import auth as auth_service
from app.services.audit import audit

router = APIRouter(prefix="/auth", tags=["Authentication"])


@router.post("/signup", status_code=201, dependencies=[Depends(auth_rate_limit)])
def signup(body: SignupIn, request: Request, db: DbSession = Depends(get_db), email: EmailProvider = Depends(email_dep)):
    user = auth_service.signup(db, email, first_name=body.first_name, last_name=body.last_name, email=body.email,
                               password=body.password, confirm_password=body.confirm_password, ip=client_ip(request))
    db.commit()
    return {"message": "Account created. Check your email for a verification token.", "user": user_out(user)}


@router.post("/verify-email", dependencies=[Depends(auth_rate_limit)])
def verify_email(body: TokenIn, db: DbSession = Depends(get_db)):
    user = auth_service.verify_email(db, body.token)
    db.commit()
    return {"message": "Email verified", "user": user_out(user)}


@router.get("/verify-email", include_in_schema=False)
def verify_email_link(token: str, db: DbSession = Depends(get_db)):
    user = auth_service.verify_email(db, token)
    db.commit()
    return {"message": "Email verified", "user": user_out(user)}


@router.post("/resend-verification", dependencies=[Depends(auth_rate_limit)])
def resend(body: EmailIn, db: DbSession = Depends(get_db), email: EmailProvider = Depends(email_dep)):
    auth_service.resend_verification(db, email, body.email)
    db.commit()
    return {"message": "If the account exists and is unverified, a verification email has been sent."}


@router.post("/login", dependencies=[Depends(auth_rate_limit)])
def login(body: LoginIn, request: Request, db: DbSession = Depends(get_db), email: EmailProvider = Depends(email_dep)):
    tokens = auth_service.login(db, email, email=body.email, password=body.password, role=None,
                                user_agent=request.headers.get("user-agent"), ip=client_ip(request))
    db.commit()
    return tokens


@router.post("/refresh", dependencies=[Depends(auth_rate_limit)])
def refresh(body: RefreshIn, request: Request, db: DbSession = Depends(get_db)):
    tokens = auth_service.refresh(db, body.refresh_token, request.headers.get("user-agent"), client_ip(request))
    db.commit()
    return tokens


@router.post("/logout")
def logout(pair: tuple[User, UserSession] = Depends(get_current_session), db: DbSession = Depends(get_db)):
    user, sess = pair
    auth_service.logout(db, sess.id, user)
    db.commit()
    return {"message": "Logged out"}


@router.post("/forgot-password", dependencies=[Depends(auth_rate_limit)])
def forgot(body: EmailIn, db: DbSession = Depends(get_db), email: EmailProvider = Depends(email_dep)):
    auth_service.forgot_password(db, email, body.email)
    db.commit()
    return {"message": "If the account exists, a password reset email has been sent."}


@router.post("/reset-password", dependencies=[Depends(auth_rate_limit)])
def reset(body: ResetPasswordIn, db: DbSession = Depends(get_db)):
    auth_service.reset_password(db, body.token, body.new_password)
    db.commit()
    return {"message": "Password reset. Please sign in again."}


@router.post("/change-password")
def change_password(body: ChangePasswordIn, pair: tuple[User, UserSession] = Depends(get_current_session),
                    db: DbSession = Depends(get_db)):
    user, sess = pair
    auth_service.change_password(db, user, body.current_password, body.new_password, sess.id)
    db.commit()
    return {"message": "Password changed"}


@router.get("/me")
def me(user: User = Depends(get_current_user)):
    return user_out(user)


@router.patch("/me")
def update_me(body: ProfileUpdateIn, user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    data = body.model_dump(exclude_unset=True)
    country = data.get("country", user.country)
    phone = data.get("phone")
    if phone and (country or "NG") == "NG":
        if not re.fullmatch(r"(\+234|0)\d{10}", phone):
            raise bad_request("Nigerian phone numbers must look like 08012345678 or +2348012345678", "invalid_phone")
    for k, v in data.items():
        setattr(user, k, v)
    audit(db, "profile.updated", actor_id=user.id, actor_role=user.role, entity_type="user", entity_id=user.id,
          metadata={"fields": sorted(data.keys())})
    db.commit()
    return user_out(user)


@router.get("/sessions")
def sessions(user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    from sqlalchemy import select

    rows = db.scalars(select(UserSession).where(UserSession.user_id == user.id).order_by(UserSession.created_at.desc()))
    return [{"id": str(s.id), "user_agent": s.user_agent, "created_at": s.created_at, "expires_at": s.expires_at,
             "revoked": s.revoked_at is not None} for s in rows]


@router.get("/me/export")
def export_my_data(user: User = Depends(get_current_user), db: DbSession = Depends(get_db)):
    """User data export (privacy)."""
    from sqlalchemy import select

    from app.api.routes.serializers import beneficiary_out, rule_out, txn_out, wallet_out
    from app.models import Beneficiary, SplitRule, Transaction, Wallet
    from app.services import ledger

    wallets = db.scalars(select(Wallet).where(Wallet.user_id == user.id)).all()
    bens = db.scalars(select(Beneficiary).where(Beneficiary.user_id == user.id)).all()
    rules = db.scalars(select(SplitRule).where(SplitRule.user_id == user.id)).all()
    txns = db.scalars(select(Transaction).where(Transaction.user_id == user.id).order_by(Transaction.created_at)).all()
    audit(db, "user.data_exported", actor_id=user.id, actor_role=user.role, entity_type="user", entity_id=user.id)
    db.commit()
    return {
        "profile": user_out(user),
        "wallets": [wallet_out(w, ledger.wallet_balance(db, user.id, w.id)) for w in wallets],
        "beneficiaries": [beneficiary_out(b) for b in bens],
        "split_rules": [rule_out(r) for r in rules],
        "transactions": [txn_out(t) for t in txns],
    }
