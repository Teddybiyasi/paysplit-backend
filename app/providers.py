"""Composition root: builds provider adapters from configuration and routes KYC by region.

This is the only module that knows concrete adapters. Domain services receive ports.
"""

from functools import lru_cache

from app.adapters.dojah import DojahVerificationProvider
from app.adapters.email import ConsoleEmailProvider, ZeptoMailSmtpEmailProvider
from app.adapters.hepaid import HePaidPaymentProvider
from app.adapters.international_kyc import InternationalKycProvider
from app.adapters.sandbox_kyc import SandboxVerificationProvider
from app.adapters.sandbox_payments import SandboxPaymentProvider
from app.core.config import get_settings
from app.ports.email import EmailProvider
from app.ports.payments import PaymentProvider
from app.ports.region import RegionRouter
from app.ports.verification import VerificationProvider


@lru_cache
def get_payment_provider() -> PaymentProvider:
    s = get_settings()
    if s.payment_provider == "hepaid":
        return HePaidPaymentProvider(s.hepaid_base_url, s.hepaid_secret_key, s.hepaid_webhook_secret)
    return SandboxPaymentProvider()


@lru_cache
def get_nigeria_kyc() -> VerificationProvider:
    s = get_settings()
    if s.kyc_provider == "dojah":
        return DojahVerificationProvider(s.dojah_base_url, s.dojah_app_id, s.dojah_secret_key, s.dojah_webhook_secret)
    return SandboxVerificationProvider(s.dojah_webhook_secret or "sandbox-kyc-webhook")


@lru_cache
def get_region_router() -> RegionRouter:
    return RegionRouter(get_nigeria_kyc(), InternationalKycProvider())


@lru_cache
def get_email_provider() -> EmailProvider:
    s = get_settings()
    if s.email_provider == "zeptomail":
        return ZeptoMailSmtpEmailProvider(
            s.smtp_host, s.smtp_port, s.smtp_security, s.smtp_username, s.smtp_password, s.email_from, s.email_from_name
        )
    return ConsoleEmailProvider()
