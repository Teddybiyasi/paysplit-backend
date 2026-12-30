from conftest import API, admin_login, make_admin, register, salary_account_ref, send_salary_webhook, verify_kyc


def setup_user(client, rules):
    a = register(client)
    verify_kyc(a)
    ids = {}
    for spec in rules:
        if spec["dest"] == "wallet":
            d = a.post("/wallets", {"name": spec["name"], "category": "savings"}).json()
        else:
            d = a.post("/beneficiaries", {"name": spec["name"], "category": "family", "bank_name": "GTBank",
                                          "bank_code": "058", "account_number": "0123456789"}).json()
        ids[spec["name"]] = d["id"]
        body = {"name": spec["name"], "destination_type": spec["dest"], "destination_id": d["id"],
                "allocation_type": spec["type"], "priority": spec["priority"]}
        if spec["type"] == "fixed":
            body["amount_kobo"] = spec["value"]
        else:
            body["percentage"] = spec["value"]
        r = a.post("/split-rules", body)
        assert r.status_code == 201, r.text
        r = a.post(f"/split-rules/{r.json()['id']}/activate")
        assert r.status_code == 200, r.text
    return a, ids


def allocations_by_name(run):
    return {x["destination_name"]: x for x in run["allocations"]}


def test_prd_example_fixed_and_percentage_on_original_salary(client, db):
    # 600,000 naira: 10% tithe, 100,000 mother, 50,000 brother, 200,000 savings
    a, ids = setup_user(client, [
        {"name": "Tithe", "dest": "beneficiary", "type": "percentage", "value": 10, "priority": 1},
        {"name": "Mother", "dest": "beneficiary", "type": "fixed", "value": 10_000_000, "priority": 2},
        {"name": "Brother", "dest": "beneficiary", "type": "fixed", "value": 5_000_000, "priority": 3},
        {"name": "Savings", "dest": "wallet", "type": "fixed", "value": 20_000_000, "priority": 4},
    ])
    ref = salary_account_ref(db, a.email)
    resp, _ = send_salary_webhook(client, ref, 60_000_000)
    assert resp.status_code == 200 and resp.json()["status"] == "processed", resp.text
    runs = a.get("/splits").json()["items"]
    assert len(runs) == 1
    run = a.get(f"/splits/{runs[0]['id']}").json()
    alloc = allocations_by_name(run)
    assert alloc["Tithe"]["allocated_kobo"] == 6_000_000
    assert alloc["Mother"]["allocated_kobo"] == 10_000_000
    assert alloc["Brother"]["allocated_kobo"] == 5_000_000
    assert alloc["Savings"]["allocated_kobo"] == 20_000_000
    assert run["status"] == "successful"
    assert run["allocated_kobo"] == 41_000_000
    assert a.get("/salary-account").json()["balance_kobo"] == 19_000_000
    wallets = a.get("/wallets").json()
    assert wallets[0]["balance_kobo"] == 20_000_000
    assert a.get("/ledger/reconciliation").json()["balanced"] is True


def test_percentage_base_does_not_shrink_after_higher_priority_rule(client, db):
    a, _ = setup_user(client, [
        {"name": "Half", "dest": "wallet", "type": "fixed", "value": 50_000_00, "priority": 1},
        {"name": "TenPct", "dest": "wallet", "type": "percentage", "value": 10, "priority": 2},
    ])
    send_salary_webhook(client, salary_account_ref(db, a.email), 100_000_00)
    run = a.get("/splits").json()["items"][0]
    alloc = allocations_by_name(a.get(f"/splits/{run['id']}").json())
    assert alloc["TenPct"]["requested_kobo"] == 10_000_00  # 10% of original 100,000 not of remaining 50,000


def test_rounding_floors_to_kobo(client, db):
    a, _ = setup_user(client, [
        {"name": "Third", "dest": "wallet", "type": "percentage", "value": 33.33, "priority": 1},
    ])
    send_salary_webhook(client, salary_account_ref(db, a.email), 100_001)  # 1,000.01 naira
    run = a.get("/splits").json()["items"][0]
    alloc = allocations_by_name(a.get(f"/splits/{run['id']}").json())
    assert alloc["Third"]["requested_kobo"] == (100_001 * 3333) // 10000


def test_insufficient_funds_skips_rule_and_continues(client, db):
    a, _ = setup_user(client, [
        {"name": "Big", "dest": "wallet", "type": "fixed", "value": 80_000_00, "priority": 1},
        {"name": "TooBig", "dest": "beneficiary", "type": "fixed", "value": 30_000_00, "priority": 2},
        {"name": "Small", "dest": "wallet", "type": "fixed", "value": 15_000_00, "priority": 3},
    ])
    send_salary_webhook(client, salary_account_ref(db, a.email), 100_000_00)
    run = a.get("/splits").json()["items"][0]
    detail = a.get(f"/splits/{run['id']}").json()
    alloc = allocations_by_name(detail)
    assert alloc["Big"]["status"] == "success"
    assert alloc["TooBig"]["status"] == "skipped" and alloc["TooBig"]["skip_reason"] == "insufficient_funds"
    assert alloc["TooBig"]["requested_kobo"] == 30_000_00 and alloc["TooBig"]["available_before_kobo"] == 20_000_00
    assert alloc["Small"]["status"] == "success"
    assert detail["status"] == "partially_completed"
    assert a.get("/salary-account").json()["balance_kobo"] == 5_000_00


def test_duplicate_webhook_and_duplicate_reference_do_not_double_credit(client, db):
    a, _ = setup_user(client, [{"name": "Save", "dest": "wallet", "type": "percentage", "value": 50, "priority": 1}])
    ref = salary_account_ref(db, a.email)
    r1, ev = send_salary_webhook(client, ref, 10_000_00, reference="va-dup-1", event_id="evt-dup-1")
    assert r1.json()["status"] == "processed"
    # exact same delivery again
    import json
    from app.providers import get_payment_provider
    raw = json.dumps(ev).encode()
    r2 = client.post(API + "/webhooks/hepaid", content=raw,
                     headers={"HePaid-Signature": get_payment_provider().sign(raw)})
    assert r2.json()["status"] == "duplicate_ignored"
    # new event id, same provider transaction reference
    r3, _ = send_salary_webhook(client, ref, 10_000_00, reference="va-dup-1", event_id="evt-dup-2")
    assert r3.json()["status"] == "duplicate_ignored"
    assert len(a.get("/salary-credits").json()) == 1
    assert len(a.get("/splits").json()["items"]) == 1
    assert a.get("/wallets").json()[0]["balance_kobo"] == 5_000_00


def test_unsigned_payment_webhook_rejected(client, db):
    a, _ = setup_user(client, [])
    resp, _ = send_salary_webhook(client, salary_account_ref(db, a.email), 1000, sign=False)
    assert resp.status_code == 401


def test_run_now_after_auto_run_does_not_resplit_allocated_funds(client, db):
    a, _ = setup_user(client, [{"name": "Save", "dest": "wallet", "type": "fixed", "value": 4_000_00, "priority": 1}])
    send_salary_webhook(client, salary_account_ref(db, a.email), 10_000_00)
    assert a.get("/wallets").json()[0]["balance_kobo"] == 4_000_00
    # remainder is unallocated; run now applies active rules to it
    r = a.post("/splits/run-now", headers={"Idempotency-Key": "k1"})
    assert r.status_code == 200, r.text
    assert r.json()["trigger"] == "manual"
    assert a.get("/wallets").json()[0]["balance_kobo"] == 8_000_00
    # same idempotency key returns same run
    r2 = a.post("/splits/run-now", headers={"Idempotency-Key": "k1"})
    assert r2.json()["id"] == r.json()["id"]
    assert a.get("/wallets").json()[0]["balance_kobo"] == 8_000_00
    # remaining 2,000 cannot cover 4,000 rule -> skipped, nothing moves
    r3 = a.post("/splits/run-now")
    assert r3.status_code == 200
    assert a.get("/wallets").json()[0]["balance_kobo"] == 8_000_00
    r4 = a.post("/splits/run-now")
    assert a.get("/salary-account").json()["balance_kobo"] == 2_000_00


def test_failed_transfer_releases_funds_and_retry_never_double_pays(client, db):
    from app.providers import get_payment_provider

    a, _ = setup_user(client, [{"name": "Mum", "dest": "beneficiary", "type": "fixed", "value": 3_000_00, "priority": 1}])
    p = get_payment_provider()
    p.next_transfer_outcomes.append("failed")
    send_salary_webhook(client, salary_account_ref(db, a.email), 10_000_00)
    txns = a.get("/transactions", params={"type": "beneficiary_transfer"}).json()["items"]
    assert len(txns) == 1 and txns[0]["status"] == "failed"
    assert a.get("/salary-account").json()["balance_kobo"] == 10_000_00  # released
    run = a.get("/splits").json()["items"][0]
    assert run["status"] == "failed"

    r = a.post(f"/transactions/{txns[0]['id']}/retry")
    assert r.status_code == 200 and r.json()["status"] == "success", r.text
    assert a.get("/salary-account").json()["balance_kobo"] == 7_000_00
    # retrying a successful transfer is a no-op
    r = a.post(f"/transactions/{txns[0]['id']}/retry")
    assert r.json()["status"] == "success"
    assert a.get("/salary-account").json()["balance_kobo"] == 7_000_00
    assert a.get("/ledger/reconciliation").json()["balanced"] is True


def test_pending_transfer_settles_via_webhook_once(client, db):
    import json
    import uuid
    from app.providers import get_payment_provider

    a, _ = setup_user(client, [{"name": "Mum", "dest": "beneficiary", "type": "fixed", "value": 3_000_00, "priority": 1}])
    p = get_payment_provider()
    p.next_transfer_outcomes.append("pending")
    send_salary_webhook(client, salary_account_ref(db, a.email), 10_000_00)
    t = a.get("/transactions", params={"type": "beneficiary_transfer"}).json()["items"][0]
    assert t["status"] == "pending"
    assert a.get("/salary-account").json()["balance_kobo"] == 7_000_00  # reserved
    assert a.get("/splits").json()["items"][0]["status"] == "pending"

    def hook(event_id):
        ev = {"id": event_id, "type": "transfer.succeeded", "data": {"reference": t["provider_reference"],
                                                                   "status": "Succeeded", "amount": 3_000_00}}
        raw = json.dumps(ev).encode()
        return client.post(API + "/webhooks/hepaid", content=raw, headers={"HePaid-Signature": p.sign(raw)})

    assert hook("evt-t1").json()["status"] == "processed"
    assert hook("evt-t1").json()["status"] == "duplicate_ignored"
    assert hook("evt-t2").json()["status"] == "processed"  # different event, same transfer: idempotent settle
    assert a.get(f"/transactions/{t['id']}").json()["status"] == "success"
    assert a.get("/salary-account").json()["balance_kobo"] == 7_000_00
    assert a.get("/splits").json()["items"][0]["status"] == "successful"
    assert a.get("/ledger/reconciliation").json()["balanced"] is True
    _ = uuid


def test_wallet_to_salary_transfer(client, db):
    a, ids = setup_user(client, [{"name": "Save", "dest": "wallet", "type": "fixed", "value": 5_000_00, "priority": 1}])
    send_salary_webhook(client, salary_account_ref(db, a.email), 10_000_00)
    wid = ids["Save"]
    r = a.post(f"/wallets/{wid}/transfer-to-salary", {"amount_kobo": 6_000_00})
    assert r.status_code == 400
    r = a.post(f"/wallets/{wid}/transfer-to-salary", {"amount_kobo": 2_000_00}, headers={"Idempotency-Key": "w1"})
    assert r.status_code == 200, r.text
    assert r.json()["type"] == "wallet_to_salary"
    assert r.json()["wallet_balance_kobo"] == 3_000_00
    assert r.json()["salary_balance_kobo"] == 7_000_00
    r2 = a.post(f"/wallets/{wid}/transfer-to-salary", {"amount_kobo": 2_000_00}, headers={"Idempotency-Key": "w1"})
    assert r2.json()["id"] == r.json()["id"]
    assert a.get(f"/wallets/{wid}").json()["balance_kobo"] == 3_000_00
    detail = a.get(f"/wallets/{wid}").json()
    assert detail["total_allocated_kobo"] == 5_000_00 and detail["total_moved_to_salary_kobo"] == 2_000_00
    assert a.delete(f"/wallets/{wid}").status_code == 409
    assert a.get("/ledger/reconciliation").json()["balanced"] is True
