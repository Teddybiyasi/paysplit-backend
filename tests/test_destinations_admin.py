from conftest import API, admin_login, make_admin, register, salary_account_ref, send_salary_webhook, verify_kyc
from test_splits import setup_user


def test_one_rule_per_destination_enforced(client):
    a = register(client)
    w = a.post("/wallets", {"name": "Rent", "category": "rent", "target_amount_kobo": 100_000_00}).json()
    body = {"name": "Rent rule", "destination_type": "wallet", "destination_id": w["id"], "allocation_type": "fixed",
            "amount_kobo": 1000, "priority": 1}
    r1 = a.post("/split-rules", body)
    assert r1.status_code == 201
    r2 = a.post("/split-rules", {**body, "name": "Second"})
    assert r2.status_code == 409 and r2.json()["error"]["code"] == "destination_has_rule"
    assert r2.json()["error"]["details"]["rule_id"] == r1.json()["id"]
    # reconfigure from destination detail
    detail = a.get(f"/wallets/{w['id']}").json()
    assert detail["linked_rule"]["id"] == r1.json()["id"]
    assert detail["target_amount_kobo"] == 100_000_00 and detail["target_progress_bps"] == 0
    upd = a.patch(f"/split-rules/{r1.json()['id']}", {"allocation_type": "percentage", "percentage": 12.5, "priority": 3})
    assert upd.status_code == 200 and upd.json()["percentage_bps"] == 1250


def test_rule_validation(client):
    a = register(client)
    w = a.post("/wallets", {"name": "S", "category": "savings"}).json()
    base = {"name": "x", "destination_type": "wallet", "destination_id": w["id"], "priority": 1}
    assert a.post("/split-rules", {**base, "allocation_type": "fixed"}).status_code == 422
    assert a.post("/split-rules", {**base, "allocation_type": "percentage", "percentage": 150}).status_code == 422
    assert a.post("/split-rules", {**base, "allocation_type": "fixed", "amount_kobo": 10, "priority": 11}).status_code == 422


def test_ownership_isolation(client):
    a = register(client)
    b = register(client)
    w = a.post("/wallets", {"name": "Mine", "category": "savings"}).json()
    ben = a.post("/beneficiaries", {"name": "Mum", "category": "family", "bank_name": "GTBank", "bank_code": "058",
                                    "account_number": "0123456789"}).json()
    rule = a.post("/split-rules", {"name": "r", "destination_type": "wallet", "destination_id": w["id"],
                                   "allocation_type": "fixed", "amount_kobo": 100, "priority": 1}).json()
    assert b.get(f"/wallets/{w['id']}").status_code == 404
    assert b.patch(f"/wallets/{w['id']}", {"name": "hack"}).status_code == 404
    assert b.delete(f"/wallets/{w['id']}").status_code == 404
    assert b.get(f"/beneficiaries/{ben['id']}").status_code == 404
    assert b.get(f"/split-rules/{rule['id']}").status_code == 404
    assert b.post("/split-rules", {"name": "steal", "destination_type": "wallet", "destination_id": w["id"],
                                   "allocation_type": "fixed", "amount_kobo": 100, "priority": 1}).status_code == 404
    assert b.get("/wallets").json() == []


def test_beneficiary_detail_masks_account(client):
    a = register(client)
    ben = a.post("/beneficiaries", {"name": "Mum", "category": "family", "bank_name": "GTBank", "bank_code": "058",
                                    "account_number": "0123456789"}).json()
    d = a.get(f"/beneficiaries/{ben['id']}").json()
    assert d["account_number"] == "******6789"
    assert d["account_name"] == "SANDBOX ACCOUNT NAME"
    assert d["linked_rule"] is None and d["recent_transfers"] == []
    bad = a.post("/beneficiaries", {"name": "X", "category": "family", "bank_name": "GTBank", "bank_code": "058",
                                    "account_number": "0000000001"})
    assert bad.status_code == 400


def test_user_cannot_access_admin(client):
    a = register(client)
    assert a.get("/admin/users").status_code == 403
    assert a.post("/admin/pay-ins", {"user_id": "00000000-0000-0000-0000-000000000000", "amount_kobo": 100}).status_code == 403
    r = client.post(API + "/admin/auth/login", json={"email": a.email, "password": a.password})
    assert r.status_code == 401


def test_admin_overview_users_and_test_pay_in(client, db):
    make_admin(db)
    admin = admin_login(client)
    verified, _ = setup_user(client, [{"name": "Save", "dest": "wallet", "type": "percentage", "value": 20, "priority": 1}])
    unverified = register(client)

    ov = admin.get("/admin/overview").json()
    assert ov["total_users"] == 2 and ov["verified_users"] == 1 and ov["unverified_users"] == 1

    users = admin.get("/admin/users").json()["items"]
    by_email = {u["email"]: u for u in users}
    assert by_email[verified.email]["eligible_for_test_pay_in"] is True
    assert by_email[unverified.email]["eligible_for_test_pay_in"] is False
    assert by_email[unverified.email]["ineligible_reason"]

    r = admin.post("/admin/pay-ins", {"user_id": by_email[unverified.email]["id"], "amount_kobo": 50_000_00})
    assert r.status_code == 400 and r.json()["error"]["code"] == "user_not_eligible"

    r = admin.post("/admin/pay-ins", {"user_id": by_email[verified.email]["id"], "amount_kobo": 50_000_00})
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["status"] == "confirmed"
    assert out["split_run"]["trigger"] == "admin"
    assert out["split_run"]["allocations"][0]["allocated_kobo"] == 10_000_00
    assert verified.get("/salary-account").json()["balance_kobo"] == 40_000_00

    detail = admin.get(f"/admin/users/{by_email[verified.email]['id']}").json()
    assert len(detail["salary_transactions"]) == 1 and detail["salary_transactions"][0]["source"] == "admin_test"
    assert len(detail["wallets"]) == 1 and len(detail["split_rules"]) == 1 and len(detail["split_runs"]) == 1
    assert admin.get("/admin/pay-ins").json()[0]["id"] == out["id"]
    assert admin.get(f"/admin/pay-ins/{out['id']}").status_code == 200
    st = admin.get("/admin/salary-transactions", params={"source": "admin_test"}).json()
    assert st["total"] == 1
    logs = admin.get("/admin/audit-logs", params={"action": "admin.test_pay_in"}).json()
    assert logs["total"] == 1
    assert admin.get("/admin/ledger/reconciliation").json()["balanced"] is True
    ov = admin.get("/admin/overview").json()
    assert ov["total_confirmed_salary_kobo"] == 50_000_00


def test_admin_pay_in_with_hepaid_waits_for_webhook(client, db, monkeypatch):
    """When the provider cannot push funds itself, the admin pay-in stays pending until the signed webhook arrives."""
    from app.ports.payments import PayInResult
    from app.providers import get_payment_provider

    make_admin(db)
    admin = admin_login(client)
    a, _ = setup_user(client, [])
    p = get_payment_provider()
    monkeypatch.setattr(p, "pay_in", lambda acct, amt, ref: PayInResult("sandbox", ref, "pending",
                                                                      raw={"instruction": "send transfer"}))
    uid = admin.get("/admin/users").json()["items"][0]["id"]
    r = admin.post("/admin/pay-ins", {"user_id": uid, "amount_kobo": 20_000_00})
    assert r.status_code == 201 and r.json()["status"] == "pending"
    assert a.get("/salary-account").json()["balance_kobo"] == 0
    send_salary_webhook(client, salary_account_ref(db, a.email), 20_000_00)
    rec = admin.get("/admin/pay-ins").json()[0]
    assert rec["status"] == "confirmed" and rec["split_run"] is not None
    assert a.get("/salary-credits").json()[0]["source"] == "admin_test"


def test_receipts_and_statements(client, db):
    a, _ = setup_user(client, [
        {"name": "Save", "dest": "wallet", "type": "fixed", "value": 2_000_00, "priority": 1},
        {"name": "Mum", "dest": "beneficiary", "type": "fixed", "value": 1_000_00, "priority": 2},
    ])
    send_salary_webhook(client, salary_account_ref(db, a.email), 10_000_00)
    items = a.get("/transactions").json()["items"]
    assert len(items) == 3
    for t in items:
        r = a.get(f"/transactions/{t['id']}/receipt")
        assert r.status_code == 200 and r.content.startswith(b"%PDF"), r.text[:200]
    other = register(client)
    assert other.get(f"/transactions/{items[0]['id']}").status_code == 404
    assert other.get(f"/transactions/{items[0]['id']}/receipt").status_code == 404

    csv = a.get("/statements", params={"format": "csv"})
    assert csv.status_code == 200 and csv.headers["content-type"].startswith("text/csv")
    text = csv.content.decode()
    assert "salary_received" in text and "salary_received_kobo,10000.00" in text
    pdf = a.get("/statements", params={"format": "pdf"})
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    filtered = a.get("/transactions", params={"type": "wallet_allocation", "status": "success"}).json()
    assert filtered["total"] == 1
    searched = a.get("/transactions", params={"q": "Mum"}).json()
    assert searched["total"] == 1


def test_dashboard_contents(client, db):
    a, _ = setup_user(client, [{"name": "Save", "dest": "wallet", "type": "fixed", "value": 2_000_00, "priority": 1}])
    a.patch("/auth/me", {"expected_salary_day": 25})
    send_salary_webhook(client, salary_account_ref(db, a.email), 10_000_00)
    d = a.get("/dashboard").json()
    assert d["confirmed_salary_total_kobo"] == 10_000_00
    assert d["total_allocated_kobo"] == 2_000_00
    assert d["salary_balance_kobo"] == 8_000_00
    assert d["total_wallet_balance_kobo"] == 2_000_00
    assert d["kyc_status"] == "approved"
    assert d["next_expected_salary_date"] and d["salary_account"]["account_number"]
    assert len(d["recent_transactions"]) == 2 and len(d["recent_splits"]) == 1


def test_notifications_created(client, db):
    a, _ = setup_user(client, [])
    send_salary_webhook(client, salary_account_ref(db, a.email), 1_000_00)
    notes = a.get("/notifications").json()
    types = {n["type"] for n in notes}
    assert "salary_received" in types and "kyc_result" in types
    r = a.post(f"/notifications/{notes[0]['id']}/read")
    assert r.json()["read"] is True


def test_expected_date_clamps_short_months():
    from datetime import date
    from app.api.routes.serializers import expected_date

    assert expected_date(31, date(2027, 2, 1)) == date(2027, 2, 28)
    assert expected_date(10, date(2026, 12, 11)) == date(2027, 1, 10)
    assert expected_date(None, date(2026, 12, 11)) is None


def test_health(client):
    assert client.get("/health").json()["status"] == "ok"
