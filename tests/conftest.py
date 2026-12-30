import os

os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://paysplit:paysplit@localhost:5432/paysplit_test")
os.environ.setdefault("PAYMENT_PROVIDER", "sandbox")
os.environ.setdefault("KYC_PROVIDER", "sandbox")
os.environ.setdefault("EMAIL_PROVIDER", "console")
os.environ.setdefault("SCHEDULER_ENABLED", "false")
os.environ.setdefault("JWT_SECRET", "test-secret-for-pytest-only-0123456789")

import hashlib
import hmac
import json
import re
import uuid

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.adapters.email import ConsoleEmailProvider
from app.db.session import Base, SessionLocal, engine
from app.main import app
from app.providers import get_nigeria_kyc, get_payment_provider

API = "/api/v1"


@pytest.fixture(scope="session", autouse=True)
def migrated():
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "head")
    yield


@pytest.fixture(autouse=True)
def clean_db(migrated):
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    ConsoleEmailProvider.outbox.clear()
    p = get_payment_provider()
    p.next_transfer_outcomes.clear()
    p.transfer_calls.clear()
    p.transfers.clear()
    yield


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def db():
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def last_token(subject_contains: str) -> str:
    for msg in reversed(ConsoleEmailProvider.outbox):
        if subject_contains.lower() in msg["subject"].lower():
            m = re.search(r"\n\n([A-Za-z0-9_\-]{20,})\n", msg["text"])
            if m:
                return m.group(1)
    raise AssertionError(f"no token email for {subject_contains}")


class Actor:
    def __init__(self, client, email, password, tokens):
        self.client = client
        self.email = email
        self.password = password
        self.tokens = tokens

    @property
    def h(self):
        return {"Authorization": f"Bearer {self.tokens['access_token']}"}

    def get(self, path, **kw):
        return self.client.get(API + path, headers=self.h, **kw)

    def post(self, path, json=None, **kw):
        headers = {**self.h, **kw.pop("headers", {})}
        return self.client.post(API + path, json=json, headers=headers, **kw)

    def patch(self, path, json=None):
        return self.client.patch(API + path, json=json, headers=self.h)

    def delete(self, path):
        return self.client.delete(API + path, headers=self.h)


def register(client, email=None, first="Ada", last="Obi", password="Password123", verify=True) -> Actor:
    email = email or f"user-{uuid.uuid4().hex[:8]}@example.com"
    r = client.post(API + "/auth/signup", json={"first_name": first, "last_name": last, "email": email,
                                               "password": password, "confirm_password": password})
    assert r.status_code == 201, r.text
    if verify:
        tok = last_token("verify")
        r = client.post(API + "/auth/verify-email", json={"token": tok})
        assert r.status_code == 200, r.text
    r = client.post(API + "/auth/login", json={"email": email, "password": password})
    tokens = r.json() if r.status_code == 200 else {}
    return Actor(client, email, password, tokens)


def complete_profile(actor: Actor):
    r = actor.patch("/auth/me", {"country": "NG", "phone": "08012345678"})
    assert r.status_code == 200, r.text


def verify_kyc(actor: Actor, id_type="nin", id_number="70123456789"):
    complete_profile(actor)
    r = actor.post("/kyc/start", {"id_type": id_type, "id_number": id_number})
    assert r.status_code == 201, r.text
    r = actor.post("/kyc/liveness", {"image_base64": "c2VsZmll"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved", r.text
    return r.json()


def make_admin(db, email="admin@example.com", password="AdminPass123"):
    from app.core.security import hash_password
    from app.models import User

    db.add(User(email=email, password_hash=hash_password(password), first_name="Admin", last_name="User", role="admin"))
    db.commit()


def admin_login(client) -> Actor:
    r = client.post(API + "/admin/auth/login", json={"email": "admin@example.com", "password": "AdminPass123"})
    assert r.status_code == 200, r.text
    return Actor(client, "admin@example.com", "AdminPass123", r.json())


def salary_account_ref(db, email) -> str:
    from app.models import CollectionAccount, User

    user = db.query(User).filter(User.email == email).one()
    return db.query(CollectionAccount).filter(CollectionAccount.user_id == user.id).one().provider_reference


def send_salary_webhook(client, account_ref: str, amount: int, reference: str | None = None, event_id: str | None = None,
                        sign=True):
    reference = reference or f"va-{uuid.uuid4().hex[:12]}"
    event = {
        "id": event_id or f"evt-{uuid.uuid4().hex}",
        "type": "virtual_account.credited",
        "mode": "Test",
        "data": {
            "transaction": {"reference": reference, "status": "Succeeded", "amount": amount, "amountPaid": amount,
                            "currency": "NGN", "sender": {"accountName": "EMPLOYER LTD"}},
            "virtualAccount": {"reference": account_ref, "accounts": []},
        },
    }
    raw = json.dumps(event).encode()
    provider = get_payment_provider()
    headers = {"Content-Type": "application/json"}
    if sign:
        headers["HePaid-Signature"] = provider.sign(raw)
    return client.post(API + "/webhooks/hepaid", content=raw, headers=headers), event


def kyc_webhook(client, reference: str, status: str, secret: str | None = None):
    provider = get_nigeria_kyc()
    body = json.dumps({"reference_id": reference, "status": status, "event_id": uuid.uuid4().hex}).encode()
    sig = hmac.new((secret or provider.webhook_secret).encode(), body, hashlib.sha256).hexdigest()
    return client.post(API + "/webhooks/dojah", content=body, headers={"x-dojah-signature": sig,
                                                                       "Content-Type": "application/json"})
