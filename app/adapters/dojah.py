"""Dojah sandbox adapter for Nigeria KYC (NIN / BVN + liveness).

Docs:
- Auth: headers ``Authorization: <secret key>`` (raw, no Bearer) and ``AppId``.
- NIN lookup: GET /api/v1/kyc/nin?nin=...
- BVN validate: GET /api/v1/kyc/bvn?bvn=...&first_name=...&last_name=...
- Liveness: POST /api/v1/ml/liveness {"image": "<base64>"}
- Webhook: ``x-dojah-signature`` = HMAC-SHA256(raw body, webhook secret), hex.
"""

import hashlib
import hmac
import json
import logging

import httpx

from app.ports.verification import (
    KycResult,
    KycStartRequest,
    KycWebhookEvent,
    LivenessResult,
    VerificationError,
    VerificationProvider,
    WebhookSignatureError,
)

logger = logging.getLogger(__name__)


def _norm(value: str | None) -> str:
    return (value or "").strip().lower()


def _safe_json(resp: httpx.Response) -> dict:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _name_matches(request: KycStartRequest, first: str | None, last: str | None) -> bool:
    given = {_norm(request.first_name), _norm(request.last_name)}
    record = {_norm(first), _norm(last)}
    given.discard("")
    record.discard("")
    return bool(given) and given == record


class DojahVerificationProvider(VerificationProvider):
    name = "dojah"

    def __init__(self, base_url: str, app_id: str, secret_key: str, webhook_secret: str, timeout: float = 20.0):
        self.base_url = base_url.rstrip("/")
        self.app_id = app_id
        self.secret_key = secret_key
        self.webhook_secret = webhook_secret
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        return {"Authorization": self.secret_key, "AppId": self.app_id, "Accept": "application/json"}

    def _get(self, path: str, params: dict) -> httpx.Response:
        try:
            return httpx.get(self.base_url + path, params=params, headers=self._headers(), timeout=self.timeout)
        except httpx.HTTPError as exc:
            raise VerificationError(f"Dojah unreachable: {exc.__class__.__name__}") from exc

    def start_kyc(self, request: KycStartRequest) -> KycResult:
        if request.id_type == "nin":
            return self._verify_nin(request)
        if request.id_type == "bvn":
            return self._verify_bvn(request)
        return KycResult(self.name, request.reference, "rejected", "Unsupported identity type for Nigeria")

    def _verify_nin(self, request: KycStartRequest) -> KycResult:
        resp = self._get("/api/v1/kyc/nin", {"nin": request.id_number})
        if resp.status_code in (400, 404):
            return KycResult(self.name, request.reference, "rejected", "NIN not found")
        if resp.status_code >= 500 or resp.status_code in (424, 429):
            return KycResult(self.name, request.reference, "in_review", "Provider temporarily unavailable")
        if resp.status_code != 200:
            raise VerificationError(f"Dojah NIN lookup failed with HTTP {resp.status_code}")
        entity = _safe_json(resp).get("entity") or {}
        if not entity:
            return KycResult(self.name, request.reference, "rejected", "NIN not found")
        if not _name_matches(request, entity.get("first_name"), entity.get("last_name")):
            return KycResult(self.name, request.reference, "rejected", "Name does not match NIN record",
                             {"matched": False})
        return KycResult(self.name, request.reference, "approved", None, {"matched": True, "id_type": "nin"})

    def _verify_bvn(self, request: KycStartRequest) -> KycResult:
        params = {"bvn": request.id_number, "first_name": request.first_name, "last_name": request.last_name}
        if request.date_of_birth:
            params["dob"] = request.date_of_birth
        resp = self._get("/api/v1/kyc/bvn", params)
        if resp.status_code in (400, 404):
            return KycResult(self.name, request.reference, "rejected", "BVN not found or invalid")
        if resp.status_code >= 500 or resp.status_code in (424, 429):
            return KycResult(self.name, request.reference, "in_review", "Provider temporarily unavailable")
        if resp.status_code != 200:
            raise VerificationError(f"Dojah BVN validation failed with HTTP {resp.status_code}")
        entity = _safe_json(resp).get("entity") or {}
        first = entity.get("first_name")
        last = entity.get("last_name")
        if isinstance(first, dict) or isinstance(last, dict):
            first_ok = bool(first.get("status")) if isinstance(first, dict) else False
            last_ok = bool(last.get("status")) if isinstance(last, dict) else False
            ok = first_ok and last_ok
            return KycResult(self.name, request.reference, "approved" if ok else "rejected",
                             None if ok else "Name does not match BVN record", {"matched": ok, "id_type": "bvn"})
        if isinstance(first, str):
            ok = _name_matches(request, first, last if isinstance(last, str) else None)
            return KycResult(self.name, request.reference, "approved" if ok else "rejected",
                             None if ok else "Name does not match BVN record", {"matched": ok})
        return KycResult(self.name, request.reference, "rejected", "BVN not found")

    def check_liveness(self, image_base64: str) -> LivenessResult:
        if image_base64.startswith("data:") and "," in image_base64[:64]:
            image_base64 = image_base64.split(",", 1)[1]
        try:
            resp = httpx.post(
                self.base_url + "/api/v1/ml/liveness",
                json={"image": image_base64},
                headers={**self._headers(), "Content-Type": "application/json"},
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            raise VerificationError(f"Dojah unreachable: {exc.__class__.__name__}") from exc
        if resp.status_code == 400:
            return LivenessResult(False, None, {"error": "invalid_image"})
        if resp.status_code != 200:
            raise VerificationError(f"Dojah liveness failed with HTTP {resp.status_code}")
        entity = _safe_json(resp).get("entity") or {}
        live = entity.get("liveness") or {}
        face = entity.get("face") or {}
        passed = bool(live.get("liveness_check")) and face.get("face_detected", True) is not False
        prob = live.get("liveness_probability")
        return LivenessResult(passed, float(prob) if prob is not None else None, {"liveness": live})

    def get_status(self, provider_reference: str) -> KycResult:
        # Direct NIN/BVN lookups are synchronous; hosted EasyOnboard results use this endpoint.
        resp = self._get("/api/v1/kyc/verification", {"reference_id": provider_reference})
        if resp.status_code != 200:
            return KycResult(self.name, provider_reference, "pending", "No provider result yet")
        body = _safe_json(resp)
        entity = body.get("entity") or body
        return KycResult(self.name, provider_reference, map_widget_status(entity), None, {})

    def handle_webhook(self, raw_body: bytes, headers: dict[str, str]) -> KycWebhookEvent:
        signature = (headers.get("x-dojah-signature") or "").strip().lower()
        if not self.webhook_secret or not signature:
            raise WebhookSignatureError("Missing Dojah signature")
        expected = hmac.new(self.webhook_secret.encode(), raw_body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise WebhookSignatureError("Invalid Dojah signature")
        try:
            event = json.loads(raw_body)
        except ValueError as exc:
            raise WebhookSignatureError("Invalid JSON") from exc
        ref = event.get("reference_id") or (event.get("metadata") or {}).get("reference_id")
        status = map_widget_status(event)
        event_id = str(
            event.get("event_id") or f"{ref}:{event.get('verification_status')}:{event.get('status')}"
        )
        return KycWebhookEvent(event_id, ref, status, event.get("verification_status"), {})


def map_widget_status(event: dict) -> str:
    vs = str(event.get("verification_status") or "").lower()
    overall = event.get("status")
    if vs == "ongoing":
        return "pending"
    if vs == "pending":
        return "in_review"
    if vs in ("failed", "abandoned"):
        return "rejected"
    if vs == "completed":
        # Completed means finished, not passed: check the overall status.
        if overall is True or str(overall).lower() in ("true", "completed", "approved", "success"):
            return "approved"
        return "rejected"
    if vs in ("approved", "rejected", "in_review"):
        return vs
    return "pending"
