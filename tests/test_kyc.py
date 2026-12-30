import hashlib
import hmac
import json

from conftest import API, complete_profile, kyc_webhook, register, verify_kyc


def test_unverified_user_can_configure_but_not_move_money(client):
    a = register(client)
    w = a.post("/wallets", {"name": "Savings", "category": "savings"})
    assert w.status_code == 201
    b = a.post("/beneficiaries", {"name": "Mum", "category": "family", "bank_name": "GTBank", "bank_code": "058",
                                  "account_number": "0123456789"})
    assert b.status_code == 201
    r = a.post("/split-rules", {"name": "Save", "destination_type": "wallet", "destination_id": w.json()["id"],
                                "allocation_type": "fixed", "amount_kobo": 1000, "priority": 1})
    assert r.status_code == 201 and r.json()["status"] == "draft"
    assert a.post(f"/split-rules/{r.json()['id']}/activate").status_code == 403
    assert a.post("/salary-account/provision").status_code == 403
    assert a.post("/splits/run-now").status_code == 403
    assert a.post(f"/wallets/{w.json()['id']}/transfer-to-salary", {"amount_kobo": 100}).status_code == 403
    assert a.get("/salary-account").json()["status"] == "not_provisioned"


def test_kyc_requires_profile(client):
    a = register(client)
    r = a.post("/kyc/start", {"id_type": "nin", "id_number": "70123456789"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "profile_incomplete"


def test_kyc_approval_provisions_salary_account_and_masks_id(client):
    a = register(client)
    out = verify_kyc(a, "bvn", "22222222222")
    assert out["salary_account"]["status"] == "active"
    assert out["salary_account"]["account_number"]
    st = a.get("/kyc/status").json()
    assert st["status"] == "approved"
    assert st["id_number_masked"].endswith("2222") and "22222222222" not in json.dumps(st)
    acct = a.get("/salary-account").json()
    assert acct["status"] == "active" and acct["balance_kobo"] == 0


def test_kyc_rejection(client):
    a = register(client)
    complete_profile(a)
    r = a.post("/kyc/start", {"id_type": "nin", "id_number": "12345678901"})
    assert r.json()["identity_status"] == "rejected"
    assert a.get("/kyc/status").json()["kyc_status"] == "rejected"


def test_liveness_failure_blocks_approval(client):
    a = register(client)
    complete_profile(a)
    a.post("/kyc/start", {"id_type": "nin", "id_number": "70123456789"})
    r = a.post("/kyc/liveness", {"image_base64": "fail-selfie"})
    assert r.json()["status"] == "rejected"
    assert a.post("/salary-account/provision").status_code == 403


def test_kyc_webhook_signature(client):
    a = register(client)
    complete_profile(a)
    ref = a.post("/kyc/start", {"id_type": "nin", "id_number": "70123456789"}).json()["reference"]
    bad = client.post(API + "/webhooks/dojah", content=json.dumps({"reference_id": ref, "status": "approved"}),
                      headers={"x-dojah-signature": "deadbeef"})
    assert bad.status_code == 401
    ok = kyc_webhook(client, ref, "rejected")
    assert ok.status_code == 200 and ok.json()["status"] == "processed"


def test_dojah_adapter_calls_real_endpoints_and_verifies_webhook():
    import httpx

    from app.adapters.dojah import DojahVerificationProvider
    from app.ports.verification import KycStartRequest, WebhookSignatureError

    calls = []

    def handler(request: httpx.Request):
        calls.append((request.method, request.url.path, dict(request.url.params), request.headers.get("authorization"),
                      request.headers.get("appid")))
        if request.url.path == "/api/v1/kyc/nin":
            return httpx.Response(200, json={"entity": {"first_name": "ADA", "last_name": "OBI"}})
        if request.url.path == "/api/v1/kyc/bvn":
            return httpx.Response(200, json={"entity": {"first_name": {"status": True, "confidence_value": 100},
                                                       "last_name": {"status": False, "confidence_value": 10}}})
        if request.url.path == "/api/v1/ml/liveness":
            return httpx.Response(200, json={"entity": {"face": {"face_detected": True},
                                                       "liveness": {"liveness_check": True,
                                                                    "liveness_probability": 98}}})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    original = httpx.get, httpx.post

    def fake_get(url, **kw):
        with httpx.Client(transport=transport) as c:
            return c.get(url, **kw)

    def fake_post(url, **kw):
        with httpx.Client(transport=transport) as c:
            return c.post(url, **kw)

    httpx.get, httpx.post = fake_get, fake_post
    try:
        p = DojahVerificationProvider("https://sandbox.dojah.io", "app-id", "secret", "whsec")
        nin = p.start_kyc(KycStartRequest("r1", "nin", "70123456789", "Ada", "Obi"))
        assert nin.status == "approved"
        bvn = p.start_kyc(KycStartRequest("r2", "bvn", "22222222222", "Ada", "Obi"))
        assert bvn.status == "rejected"
        assert p.check_liveness("aW1n").passed is True
    finally:
        httpx.get, httpx.post = original
    assert calls[0][1] == "/api/v1/kyc/nin" and calls[0][3] == "secret" and calls[0][4] == "app-id"
    assert calls[1][1] == "/api/v1/kyc/bvn"

    body = json.dumps({"reference_id": "r1", "verification_status": "Completed", "status": True}).encode()
    sig = hmac.new(b"whsec", body, hashlib.sha256).hexdigest()
    ev = p.handle_webhook(body, {"x-dojah-signature": sig})
    assert ev.status == "approved" and ev.provider_reference == "r1"
    try:
        p.handle_webhook(body, {"x-dojah-signature": "00"})
        raise AssertionError("should reject")
    except WebhookSignatureError:
        pass


def test_region_router_selects_provider():
    from app.adapters.international_kyc import InternationalKycProvider
    from app.adapters.sandbox_kyc import SandboxVerificationProvider
    from app.ports.region import RegionRouter

    rr = RegionRouter(SandboxVerificationProvider(), InternationalKycProvider())
    assert rr.for_country("NG").name == "sandbox"
    assert rr.for_country(None).name == "sandbox"
    assert rr.for_country("GB").name == "international"
