from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session as DbSession

from app.api.deps import email_dep, payments_dep, router_dep
from app.db.session import get_db
from app.ports.email import EmailProvider
from app.ports.payments import PaymentProvider
from app.ports.payments import WebhookSignatureError as PaySigError
from app.ports.verification import WebhookSignatureError as KycSigError
from app.ports.region import RegionRouter
from app.services.kyc import apply_kyc_webhook
from app.services.splits import apply_payment_webhook, record_webhook_event

router = APIRouter(prefix="/webhooks", tags=["Webhooks"])


def _lower_headers(request: Request) -> dict[str, str]:
    return {k.lower(): v for k, v in request.headers.items()}


async def _payments_webhook(request: Request, db: DbSession, payments: PaymentProvider, email: EmailProvider):
    raw = await request.body()
    try:
        event = payments.handle_webhook(raw, _lower_headers(request))
    except PaySigError:
        return JSONResponse({"error": {"code": "invalid_signature", "message": "Invalid webhook signature"}}, 401)
    result = apply_payment_webhook(db, payments, email, event)
    db.commit()
    return result


@router.post("/payments")
async def payments_webhook(request: Request, db: DbSession = Depends(get_db),
                           payments: PaymentProvider = Depends(payments_dep), email: EmailProvider = Depends(email_dep)):
    return await _payments_webhook(request, db, payments, email)


@router.post("/hepaid")
async def hepaid_webhook(request: Request, db: DbSession = Depends(get_db),
                         payments: PaymentProvider = Depends(payments_dep), email: EmailProvider = Depends(email_dep)):
    return await _payments_webhook(request, db, payments, email)


async def _kyc_webhook(request: Request, db: DbSession, rr: RegionRouter, payments: PaymentProvider,
                       email: EmailProvider, which: str):
    raw = await request.body()
    provider = rr.international if which == "international" else rr.nigeria
    try:
        event = provider.handle_webhook(raw, _lower_headers(request))
    except KycSigError:
        return JSONResponse({"error": {"code": "invalid_signature", "message": "Invalid webhook signature"}}, 401)
    if not record_webhook_event(db, provider.name, event.event_id, "kyc", None):
        return {"status": "duplicate_ignored"}
    rec = apply_kyc_webhook(db, payments, email, event.provider_reference, event.status) if event.provider_reference else None
    db.commit()
    return {"status": "processed" if rec else "unknown_reference"}


@router.post("/kyc")
async def kyc_webhook(request: Request, db: DbSession = Depends(get_db), rr: RegionRouter = Depends(router_dep),
                      payments: PaymentProvider = Depends(payments_dep), email: EmailProvider = Depends(email_dep)):
    return await _kyc_webhook(request, db, rr, payments, email, "nigeria")


@router.post("/dojah")
async def dojah_webhook(request: Request, db: DbSession = Depends(get_db), rr: RegionRouter = Depends(router_dep),
                        payments: PaymentProvider = Depends(payments_dep), email: EmailProvider = Depends(email_dep)):
    return await _kyc_webhook(request, db, rr, payments, email, "nigeria")
