import pytest
from sqlalchemy import select

from app.models import LedgerEntry
from app.services import ledger
from conftest import register, salary_account_ref, send_salary_webhook
from test_splits import setup_user


def test_every_ledger_transaction_balances(client, db):
    a, _ = setup_user(client, [
        {"name": "Save", "dest": "wallet", "type": "percentage", "value": 25, "priority": 1},
        {"name": "Mum", "dest": "beneficiary", "type": "fixed", "value": 1_000_00, "priority": 2},
    ])
    send_salary_webhook(client, salary_account_ref(db, a.email), 10_000_00)
    rows = db.execute(select(LedgerEntry.ledger_transaction_id, LedgerEntry.debit_kobo, LedgerEntry.credit_kobo)).all()
    sums = {}
    for tx, d, c in rows:
        s = sums.setdefault(tx, [0, 0])
        s[0] += d
        s[1] += c
    assert sums and all(d == c for d, c in sums.values())
    rep = ledger.reconcile(db)
    assert rep["balanced"] and rep["assets_kobo"] == rep["liabilities_kobo"]


def test_unbalanced_post_rejected(client, db):
    a = register(client)
    from app.models import User
    user = db.query(User).filter(User.email == a.email).one()
    with pytest.raises(ledger.LedgerImbalance):
        ledger.post(db, kind="bad", description="bad", postings=[
            ledger.Posting(ledger.salary_account(db, user.id), debit=100),
            ledger.Posting(ledger.provider_settlement_account(db), credit=90),
        ])
    db.rollback()


def test_hepaid_signature_verification():
    import json
    import time
    from app.adapters.hepaid import HePaidPaymentProvider
    from app.adapters.sandbox_payments import SandboxPaymentProvider
    from app.ports.payments import WebhookSignatureError

    secret = "whsec_test_secret"
    signer = SandboxPaymentProvider(secret)
    p = HePaidPaymentProvider("https://example.invalid/v1", "key", secret)
    body = json.dumps({"id": "e1", "type": "transfer.failed", "data": {"reference": "pst-1", "amount": 5,
                                                                      "failureReason": "x"}}).encode()
    ev = p.handle_webhook(body, {"hepaid-signature": signer.sign(body)})
    assert ev.kind == "transfer_update" and ev.status == "failed"
    with pytest.raises(WebhookSignatureError):
        p.handle_webhook(body + b" ", {"hepaid-signature": signer.sign(body)})
    with pytest.raises(WebhookSignatureError):
        p.handle_webhook(body, {"hepaid-signature": signer.sign(body, int(time.time()) - 1000)})
