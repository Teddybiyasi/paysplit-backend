"""In-process KYC simulator for local development and automated tests only.

Never enable it in a deployed environment that handles real users. It mirrors the
Dojah sandbox test values: NIN 70123456789 and BVN 22222222222 are found.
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

SANDBOX_NIN = "70123456789"
SANDBOX_BVN = "22222222222"


class SandboxVerificationProvider(VerificationProvider):
    name = "sandbox"

    def __init__(self, webhook_secret: str = "sandbox-kyc-webhook"):
        self.webhook_secret = webhook_secret
        self._results: dict[str, str] = {}

    def start_kyc(self, request: KycStartRequest) -> KycResult:
        valid = (request.id_type == "nin" and request.id_number == SANDBOX_NIN) or (
            request.id_type == "bvn" and request.id_number == SANDBOX_BVN
        )
        if request.id_number.endswith("0000"):
            status, reason = "in_review", "Manual review"
        elif valid:
            status, reason = "approved", None
        else:
            status, reason = "rejected", "Identity not found in sandbox"
        self._results[request.reference] = status
        return KycResult(self.name, request.reference, status, reason, {"sandbox": True})

    def check_liveness(self, image_base64: str) -> LivenessResult:
        # Convention for tests: an image payload starting with "fail" fails liveness.
        passed = not image_base64.startswith("fail")
        return LivenessResult(passed, 98.0 if passed else 12.0, {"sandbox": True})

    def get_status(self, provider_reference: str) -> KycResult:
        return KycResult(self.name, provider_reference, self._results.get(provider_reference, "pending"))

    def handle_webhook(self, raw_body: bytes, headers: dict[str, str]) -> KycWebhookEvent:
        sig = headers.get("x-dojah-signature", "")
        expected = hmac.new(self.webhook_secret.encode(), raw_body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            raise WebhookSignatureError("Invalid signature")
        event = json.loads(raw_body)
        return KycWebhookEvent(
            str(event.get("event_id") or event.get("reference_id")),
            event.get("reference_id"),
            event.get("status", "pending"),
            event.get("reason"),
            {},
        )
