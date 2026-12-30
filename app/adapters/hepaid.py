"""HePaid test-environment adapter.

Base URL (test): https://hepaid-be-dev-14573850302.europe-west1.run.app/v1
Auth: ``Authorization: Bearer <secret key>``. Writes need an ``Idempotency-Key`` header.
Responses are wrapped in {success, data, error}. Amounts are integer minor units (kobo).

- Create virtual account: POST /virtual-accounts
- Transfer: POST /transfers ; GET /transfers/{reference}
- Name enquiry: GET /banks/resolve?currency=NGN&bankCode=..&accountNumber=..
- Webhook: ``HePaid-Signature: t=<unix>,v1=<hex>`` where v1 = HMAC-SHA256("{t}." + raw body, whsec secret).
- Events: virtual_account.credited, transfer.succeeded, transfer.failed, transfer.reversed.
"""

import hashlib
import hmac
import json
import logging
import time

import httpx

from app.ports.payments import (
    AccountNameResult,
    CollectionAccountRequest,
    CollectionAccountResult,
    PayInResult,
    PaymentError,
    PaymentProvider,
    PaymentWebhookEvent,
    TransferRequest,
    TransferResult,
    WebhookSignatureError,
)

logger = logging.getLogger(__name__)

TRANSFER_STATUS = {
    "Pending": "pending",
    "Processing": "pending",
    "Succeeded": "success",
    "Failed": "failed",
    "Reversed": "reversed",
}


class HePaidPaymentProvider(PaymentProvider):
    name = "hepaid"

    def __init__(self, base_url: str, secret_key: str, webhook_secret: str, timeout: float = 25.0,
                 signature_tolerance: int = 300):
        self.base_url = base_url.rstrip("/")
        self.secret_key = secret_key
        self.webhook_secret = webhook_secret
        self.timeout = timeout
        self.signature_tolerance = signature_tolerance

    def _headers(self, idempotency_key: str | None = None) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.secret_key}", "Accept": "application/json"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    def _request(self, method: str, path: str, *, json_body: dict | None = None, params: dict | None = None,
                 idempotency_key: str | None = None) -> tuple[int, dict]:
        try:
            resp = httpx.request(
                method,
                self.base_url + path,
                json=json_body,
                params=params,
                headers=self._headers(idempotency_key),
                timeout=self.timeout,
            )
        except httpx.TimeoutException as exc:
            raise PaymentError("HePaid request timed out", uncertain=True) from exc
        except httpx.HTTPError as exc:
            raise PaymentError(f"HePaid unreachable: {exc.__class__.__name__}", uncertain=True) from exc
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        return resp.status_code, body

    @staticmethod
    def _error_message(status: int, body: dict) -> str:
        err = body.get("error") or {}
        return f"HePaid HTTP {status}: {err.get('code') or 'error'} {err.get('message') or ''}".strip()

    def create_collection_account(self, request: CollectionAccountRequest) -> CollectionAccountResult:
        payload: dict = {
            "reference": request.reference,
            "customer": {
                "email": request.customer_email,
                "name": request.customer_name,
                "externalId": request.external_id,
            },
            "accountName": request.customer_name[:100],
            "currency": request.currency,
            "metadata": {"userId": request.external_id},
        }
        if request.identity_type and request.identity_number:
            payload["identity"] = {"type": request.identity_type, "number": request.identity_number}
        status, body = self._request("POST", "/virtual-accounts", json_body=payload,
                                     idempotency_key=f"va-{request.reference}")
        if status >= 500:
            raise PaymentError(self._error_message(status, body), uncertain=True)
        if status >= 400 or not body.get("success"):
            # A repeated reference returns a conflict; fetch the existing account instead.
            if status == 409:
                return self.get_collection_account(request.reference)
            raise PaymentError(self._error_message(status, body))
        return self._account_result(body.get("data") or {})

    def get_collection_account(self, reference: str) -> CollectionAccountResult:
        status, body = self._request("GET", f"/virtual-accounts/{reference}")
        if status != 200 or not body.get("success"):
            raise PaymentError(self._error_message(status, body))
        return self._account_result(body.get("data") or {})

    def _account_result(self, data: dict) -> CollectionAccountResult:
        accounts = data.get("accounts") or []
        first = accounts[0] if accounts else {}
        raw_status = str(data.get("status") or "")
        status = "active" if raw_status == "Active" and first.get("accountNumber") else (
            "failed" if raw_status in ("Failed", "Deallocated") else "pending"
        )
        return CollectionAccountResult(
            provider=self.name,
            provider_reference=data.get("reference"),
            provider_account_id=data.get("id"),
            account_number=first.get("accountNumber"),
            account_name=first.get("accountName") or data.get("accountName"),
            bank_name=first.get("bankName"),
            bank_code=first.get("bankCode"),
            status=status,
            raw={"status": raw_status, "accounts": len(accounts)},
        )

    def pay_in(self, account_reference: str, amount_kobo: int, reference: str) -> PayInResult:
        """HePaid has no API that credits a virtual account; test salary arrives by bank transfer
        (e.g. the Monnify bank simulator) and is confirmed by the virtual_account.credited webhook.
        This returns the account details so the caller can record a pending test pay-in."""
        account = self.get_collection_account(account_reference)
        return PayInResult(
            provider=self.name,
            provider_reference=reference,
            status="pending",
            raw={
                "account_number": account.account_number,
                "bank_name": account.bank_name,
                "amount_kobo": amount_kobo,
                "instruction": "Send a test bank transfer to this virtual account; the signed webhook confirms it.",
            },
        )

    def verify_transaction(self, reference: str) -> TransferResult:
        status, body = self._request("GET", f"/transfers/{reference}")
        if status == 404:
            return TransferResult(self.name, reference, "failed", failure_reason="not_found")
        if status != 200 or not body.get("success"):
            raise PaymentError(self._error_message(status, body), uncertain=True)
        return self._transfer_result(body.get("data") or {}, reference)

    def transfer(self, request: TransferRequest) -> TransferResult:
        payload = {
            "reference": request.reference,
            "amount": int(request.amount_kobo),
            "currency": request.currency,
            "recipient": {
                "bankCode": request.bank_code,
                "accountNumber": request.account_number,
                "accountName": request.account_name,
            },
            "narration": (request.narration or "PaySplit")[:100],
        }
        status, body = self._request("POST", "/transfers", json_body=payload, idempotency_key=request.idempotency_key)
        if status >= 500 or status == 429:
            raise PaymentError(self._error_message(status, body), uncertain=True)
        if status >= 400 or not body.get("success"):
            code = ((body.get("error") or {}).get("code")) or ""
            if code in ("idempotency_key_reused",):
                raise PaymentError(self._error_message(status, body), uncertain=True)
            return TransferResult(self.name, request.reference, "failed", failure_reason=self._error_message(status, body))
        return self._transfer_result(body.get("data") or {}, request.reference)

    def _transfer_result(self, data: dict, reference: str) -> TransferResult:
        return TransferResult(
            provider=self.name,
            provider_reference=data.get("reference") or reference,
            status=TRANSFER_STATUS.get(str(data.get("status")), "pending"),
            fee_kobo=int(data.get("fee") or 0),
            failure_reason=data.get("failureReason"),
            raw={"status": data.get("status")},
        )

    def resolve_account(self, bank_code: str, account_number: str) -> AccountNameResult | None:
        status, body = self._request(
            "GET", "/banks/resolve",
            params={"currency": "NGN", "bankCode": bank_code, "accountNumber": account_number},
        )
        if status != 200 or not body.get("success"):
            return None
        data = body.get("data") or {}
        if not data.get("accountName"):
            return None
        return AccountNameResult(bank_code, account_number, data["accountName"], data.get("bankName"))

    def list_banks(self) -> list[dict]:
        status, body = self._request("GET", "/banks", params={"currency": "NGN"})
        if status != 200 or not body.get("success"):
            return []
        data = body.get("data")
        return data if isinstance(data, list) else (data or {}).get("banks", [])

    def verify_signature(self, raw_body: bytes, header: str, now: float | None = None) -> bool:
        parts = dict(p.split("=", 1) for p in (header or "").split(",") if "=" in p)
        t, v1 = parts.get("t", "").strip(), parts.get("v1", "").strip().lower()
        if not t.isdigit() or not v1 or not self.webhook_secret:
            return False
        expected = hmac.new(self.webhook_secret.encode(), f"{t}.".encode() + raw_body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, v1):
            return False
        current = time.time() if now is None else now
        return abs(current - int(t)) <= self.signature_tolerance

    def handle_webhook(self, raw_body: bytes, headers: dict[str, str]) -> PaymentWebhookEvent:
        if not self.verify_signature(raw_body, headers.get("hepaid-signature", "")):
            raise WebhookSignatureError("Invalid HePaid signature")
        try:
            event = json.loads(raw_body)
        except ValueError as exc:
            raise WebhookSignatureError("Invalid JSON") from exc
        return normalize_hepaid_event(event)


def normalize_hepaid_event(event: dict) -> PaymentWebhookEvent:
    etype = str(event.get("type") or "")
    event_id = str(event.get("id") or "")
    data = event.get("data") or {}
    if etype == "virtual_account.credited":
        txn = data.get("transaction") or {}
        va = data.get("virtualAccount") or {}
        accounts = va.get("accounts") or []
        amount = txn.get("amountPaid") or txn.get("amount") or 0
        ok = str(txn.get("status")) == "Succeeded"
        return PaymentWebhookEvent(
            event_id=event_id,
            kind="salary_credit" if ok else "ignored",
            provider_reference=txn.get("reference") or txn.get("id"),
            account_reference=va.get("reference"),
            account_number=accounts[0].get("accountNumber") if accounts else None,
            amount_kobo=int(amount),
            currency=txn.get("currency") or "NGN",
            status="success" if ok else "pending",
            sender_name=(txn.get("sender") or {}).get("accountName"),
            raw={"type": etype},
        )
    if etype in ("transfer.succeeded", "transfer.failed", "transfer.reversed"):
        status = {"transfer.succeeded": "success", "transfer.failed": "failed", "transfer.reversed": "reversed"}[etype]
        return PaymentWebhookEvent(
            event_id=event_id,
            kind="transfer_update",
            provider_reference=data.get("reference"),
            amount_kobo=int(data.get("amount") or 0),
            currency=data.get("currency") or "NGN",
            status=status,
            failure_reason=data.get("failureReason"),
            raw={"type": etype},
        )
    return PaymentWebhookEvent(event_id=event_id, kind="ignored", raw={"type": etype})
