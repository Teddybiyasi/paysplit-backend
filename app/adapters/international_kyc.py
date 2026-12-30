"""International KYC adapter placeholder.

Demonstrates the multi-region port: a global provider (Stripe Identity, Persona, Didit, Sumsub)
would implement the same VerificationProvider methods and map its statuses onto
pending / in_review / approved / rejected. Until a global provider is configured,
sessions stay in review for manual follow-up.
"""

import hashlib
import hmac
import json

from app.ports.verification import (
    KycResult,
    KycStartRequest,
    KycWebhookEvent,
    LivenessResult,
    VerificationProvider,
    WebhookSignatureError,
)


class InternationalKycProvider(VerificationProvider):
    name = "international"

    def __init__(self, webhook_secret: str = ""):
        self.webhook_secret = webhook_secret

    def start_kyc(self, request: KycStartRequest) -> KycResult:
        return KycResult(self.name, request.reference, "in_review", "International verification awaits provider review")

    def check_liveness(self, image_base64: str) -> LivenessResult:
        return LivenessResult(False, None, {"reason": "international_provider_not_configured"})

    def get_status(self, provider_reference: str) -> KycResult:
        return KycResult(self.name, provider_reference, "in_review")

    def handle_webhook(self, raw_body: bytes, headers: dict[str, str]) -> KycWebhookEvent:
        signature = headers.get("x-kyc-signature", "")
        if not self.webhook_secret:
            raise WebhookSignatureError("International webhook secret not configured")
        expected = hmac.new(self.webhook_secret.encode(), raw_body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise WebhookSignatureError("Invalid signature")
        event = json.loads(raw_body)
        mapping = {
            "verified": "approved",
            "approved": "approved",
            "requires_input": "rejected",
            "declined": "rejected",
            "processing": "in_review",
        }
        status = mapping.get(str(event.get("status", "")).lower(), "pending")
        return KycWebhookEvent(str(event.get("id")), event.get("reference"), status, None, {})
