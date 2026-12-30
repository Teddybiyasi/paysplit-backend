"""In-process payment simulator for local development and automated tests only.

It implements the same PaymentProvider port as HePaid, signs its webhooks with the
HePaid scheme, and lets tests script transfer outcomes (success, pending, failure).
"""

import hashlib
import hmac
import itertools
import json
import threading
import time

from app.adapters.hepaid import normalize_hepaid_event
from app.ports.payments import (
    AccountNameResult,
    CollectionAccountRequest,
    CollectionAccountResult,
    PayInResult,
    PaymentProvider,
    PaymentWebhookEvent,
    TransferRequest,
    TransferResult,
    WebhookSignatureError,
)


class SandboxPaymentProvider(PaymentProvider):
    name = "sandbox"

    def __init__(self, webhook_secret: str = "sandbox-payments-webhook"):
        self.webhook_secret = webhook_secret
        self._lock = threading.Lock()
        self._counter = itertools.count(1)
        self.accounts: dict[str, CollectionAccountResult] = {}
        self.transfers: dict[str, TransferResult] = {}
        self.transfer_calls: list[str] = []
        # Scripted outcomes consumed in order: "success" | "pending" | "failed" | "uncertain".
        self.next_transfer_outcomes: list[str] = []
        self.default_transfer_outcome = "success"

    def create_collection_account(self, request: CollectionAccountRequest) -> CollectionAccountResult:
        with self._lock:
            existing = self.accounts.get(request.reference)
            if existing:
                return existing
            n = next(self._counter)
            result = CollectionAccountResult(
                provider=self.name,
                provider_reference=request.reference,
                provider_account_id=f"sbx-va-{n}",
                account_number=f"90{n:08d}",
                account_name=request.customer_name,
                bank_name="PaySplit Sandbox Bank",
                bank_code="999",
                status="active",
            )
            self.accounts[request.reference] = result
            return result

    def pay_in(self, account_reference: str, amount_kobo: int, reference: str) -> PayInResult:
        # The simulator confirms immediately; the service then runs the same confirmation path as a webhook.
        return PayInResult(self.name, reference, "success", raw={"account_reference": account_reference})

    def verify_transaction(self, reference: str) -> TransferResult:
        return self.transfers.get(reference) or TransferResult(self.name, reference, "pending")

    def transfer(self, request: TransferRequest) -> TransferResult:
        from app.ports.payments import PaymentError

        with self._lock:
            self.transfer_calls.append(request.idempotency_key)
            existing = self.transfers.get(request.reference)
            if existing and existing.status in ("success", "pending"):
                return existing
            outcome = self.next_transfer_outcomes.pop(0) if self.next_transfer_outcomes else self.default_transfer_outcome
            if outcome == "uncertain":
                # Simulate a timeout where the provider may or may not have accepted the transfer.
                self.transfers[request.reference] = TransferResult(self.name, request.reference, "pending")
                raise PaymentError("sandbox timeout", uncertain=True)
            result = TransferResult(
                self.name,
                request.reference,
                outcome,
                failure_reason="Simulated failure" if outcome == "failed" else None,
            )
            self.transfers[request.reference] = result
            return result

    def settle_transfer(self, reference: str, status: str) -> None:
        self.transfers[reference] = TransferResult(self.name, reference, status)

    def resolve_account(self, bank_code: str, account_number: str) -> AccountNameResult | None:
        if not account_number.isdigit() or len(account_number) != 10 or account_number.startswith("0000"):
            return None
        return AccountNameResult(bank_code, account_number, "SANDBOX ACCOUNT NAME", "Sandbox Bank")

    def sign(self, raw_body: bytes, t: int | None = None) -> str:
        t = int(time.time()) if t is None else t
        v1 = hmac.new(self.webhook_secret.encode(), f"{t}.".encode() + raw_body, hashlib.sha256).hexdigest()
        return f"t={t},v1={v1}"

    def handle_webhook(self, raw_body: bytes, headers: dict[str, str]) -> PaymentWebhookEvent:
        header = headers.get("hepaid-signature", "")
        parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
        t, v1 = parts.get("t", ""), parts.get("v1", "")
        if not t.isdigit():
            raise WebhookSignatureError("Invalid signature")
        expected = hmac.new(self.webhook_secret.encode(), f"{t}.".encode() + raw_body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, v1) or abs(time.time() - int(t)) > 300:
            raise WebhookSignatureError("Invalid signature")
        return normalize_hepaid_event(json.loads(raw_body))
