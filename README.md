# PaySplit Backend

PaySplit automatically distributes a confirmed salary payment into purpose-based **Wallets** and external **Beneficiaries** using split rules the user configures. This repository is the backend API and engine for the Talent Nation Backend Engineer assessment: authentication, KYC, dedicated salary collection accounts, split engine, double-entry ledger, scheduler, receipts, statements and admin tooling.

- Stack: Python 3.12+, FastAPI, SQLAlchemy 2.0, Alembic, PostgreSQL, Pydantic v2, APScheduler, PyJWT, Argon2, httpx, ReportLab.
- Money is always **integer kobo**. No floats are used for money.
- Providers sit behind ports: `VerificationProvider` (Dojah for Nigeria, international stub), `PaymentProvider` (HePaid), `EmailProvider` (ZeptoMail SMTP).

## Live Deployment & Demo

- Live API: https://paysplit-api-ugkk.onrender.com
- Interactive Swagger docs: https://paysplit-api-ugkk.onrender.com/docs
- OpenAPI spec: [`docs/openapi.json`](docs/openapi.json) and https://paysplit-api-ugkk.onrender.com/openapi.json
- Postman collection: [`docs/paysplit.postman_collection.json`](docs/paysplit.postman_collection.json) (defaults to the live URL; set `base_url` to `http://localhost:8000` for local)
- curl walkthrough: [`docs/curl_examples.sh`](docs/curl_examples.sh) (defaults to the live URL; `BASE_URL=http://localhost:8000` for local)
- Tool-choice writeup: [`docs/TOOL_CHOICES.md`](docs/TOOL_CHOICES.md)
- Demo video (3:30, 1280x720): [`docs/paysplit_demo.mp4`](docs/paysplit_demo.mp4)

## Architecture

```
            HTTP clients / provider webhooks
                         |
                 app/api/routes  (auth, KYC, wallets, beneficiaries,
                 rules, splits, transactions, admin, webhooks)
                         |
        +----------------+------------------+
        |                                   |
 app/services (domain)              app/ports (interfaces)
  auth, kyc, splits (engine),        VerificationProvider
  ledger (double-entry),             PaymentProvider
  notifications, documents           EmailProvider
  scheduler                          RegionRouter
        |                                   ^
        v                                   | implements
   PostgreSQL  <------------------  app/adapters
   (ledger, rules, runs,             dojah.py, international_kyc.py,
    transactions, audit)             hepaid.py, zeptomail/email.py,
                                     sandbox_* (local/tests only)
                                     app/providers.py = composition root
```

The split engine, ledger and scheduler never import a vendor adapter. They receive port objects; `app/providers.py` is the only module that constructs adapters, chosen by environment variables.

## Quick start (local)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env          # edit values; never commit .env

# PostgreSQL database
createdb paysplit             # or use docker compose up db

alembic upgrade head
uvicorn app.main:app --reload
```

Open http://localhost:8000/docs for Swagger UI.

For local development without provider keys keep `PAYMENT_PROVIDER=sandbox`, `KYC_PROVIDER=sandbox`, `EMAIL_PROVIDER=console`. The console email adapter records outgoing mail (verification and reset tokens) in memory; the server log only records the subject. Use the sandbox providers only for development and tests.

## Docker

```bash
cp .env.example .env
docker compose up --build
```

The API container runs `alembic upgrade head` on start.

## Environment variables

| Variable | Purpose |
| --- | --- |
| `DATABASE_URL` | SQLAlchemy URL, `postgresql+psycopg://...` (Neon: add `?sslmode=require`) |
| `JWT_SECRET` | Signing key for access tokens |
| `PII_ENCRYPTION_KEY` | Fernet key encrypting BVN/NIN at rest |
| `ADMIN_EMAIL`, `ADMIN_PASSWORD` | Optional bootstrap admin created on startup |
| `PAYMENT_PROVIDER` | `hepaid` or `sandbox` |
| `HEPAID_BASE_URL`, `HEPAID_SECRET_KEY`, `HEPAID_WEBHOOK_SECRET` | HePaid test API and webhook signing secret (`whsec_...`) |
| `KYC_PROVIDER` | `dojah` or `sandbox` |
| `DOJAH_BASE_URL`, `DOJAH_APP_ID`, `DOJAH_SECRET_KEY`, `DOJAH_WEBHOOK_SECRET` | Dojah sandbox credentials and webhook secret |
| `EMAIL_PROVIDER` | `zeptomail` or `console` |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_SECURITY`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `EMAIL_FROM` | ZeptoMail SMTP (`smtp.zeptomail.com`, 587 STARTTLS or 465 SSL) |
| `SCHEDULER_ENABLED`, `SCHEDULER_INTERVAL_MINUTES`, `TRANSFER_MAX_ATTEMPTS` | Background maintenance |
| `VERIFIED_MAX_TRANSFER_KOBO` | Per-transfer limit for verified users |

## Main flows

1. **Register** `POST /api/v1/auth/signup` → verification email → `POST /api/v1/auth/verify-email` → `POST /api/v1/auth/login` (access token + rotating refresh token).
2. **Profile** `PATCH /api/v1/auth/me` with `country` and `phone`.
3. **KYC** `POST /api/v1/kyc/start` (`bvn` or `nin`) → `POST /api/v1/kyc/liveness`. When both pass, status is `approved` and the salary collection account is provisioned automatically.
4. **Destinations** create wallets and beneficiaries (account name resolved through the payment provider).
5. **Rules** create draft rules, then activate (activation requires approved KYC). One rule per destination.
6. **Salary** arrives as a signed `virtual_account.credited` webhook (`POST /api/v1/webhooks/hepaid`) or via an admin test pay-in. The credit is recorded once and the automatic split runs.
7. **Run Now** `GET /api/v1/splits/preview` then `POST /api/v1/splits/run-now` splits unallocated salary only.
8. **Records** dashboard, split history, transactions, PDF receipts, CSV/PDF statements, notifications.

## Split engine rules

- Only `active` rules run, ordered by `priority` ascending (1 is highest), then creation time.
- Percentage rules are computed on the **original confirmed salary** of the pay-in, in basis points, rounded **down** to whole kobo.
- Each rule is checked against the funds remaining after earlier successful allocations. A rule whose full amount is not available is **skipped** (`insufficient_funds`) with requested and available amounts recorded; later rules are still evaluated.
- The remainder stays in the salary account.
- Run status: `successful`, `partially_completed`, `failed`, `pending` (external transfers awaiting confirmation).
- The expected salary date is informational and never triggers a split.

## Ledger

| Movement | Debit | Credit |
| --- | --- | --- |
| Salary received | Provider settlement (asset) | User salary account |
| Allocation to wallet | User salary account | User wallet |
| Beneficiary payout reserved | User salary account | Payout clearing |
| Beneficiary payout settled | Payout clearing | Provider settlement |
| Beneficiary payout failed (release) | Payout clearing | User salary account |
| Wallet → salary account | User wallet | User salary account |

Balances are derived from `ledger_entries`. `post()` rejects unbalanced transactions, and `GET /api/v1/ledger/reconciliation` checks that every ledger transaction balances and that assets equal liabilities.

## Idempotency

- Salary credits are unique on `(provider, provider_reference)`; webhook deliveries are unique on `(provider, event_id)`.
- Automatic runs are unique on `(user_id, "auto:<salary_credit_id>")`; manual runs accept an `Idempotency-Key`.
- Allocations are unique on `(split_run_id, rule_id)`.
- Each beneficiary transfer has a provider reference used as the HePaid `reference` and `Idempotency-Key`. An uncertain provider response leaves the transfer `pending` with funds reserved until reconciliation; retries of failed transfers re-reserve funds and use a new reference only after the previous attempt definitively failed.
- Wallet-to-salary transfers accept an `Idempotency-Key`.
- Money movements for a user are serialized with a row lock on the user's salary ledger account.

## Scheduler

APScheduler runs maintenance every `SCHEDULER_INTERVAL_MINUTES`: processes confirmed salary credits that missed their automatic split, reconciles pending transfers with the provider, and retries failed transfers up to `TRANSFER_MAX_ATTEMPTS`.

## Tests

```bash
createdb paysplit_test
pytest
```

Tests run against PostgreSQL (`paysplit_test` by default, override with `DATABASE_URL`) and apply Alembic migrations.

## API documentation

- `docs/openapi.json` — OpenAPI 3 spec exported from the app
- `docs/paysplit.postman_collection.json` — Postman v2.1 collection (regenerate with `python scripts/generate_postman.py`)
- `docs/curl_examples.sh` — curl walkthrough
- `docs/TOOL_CHOICES.md` — tool-choice writeup

## Live deployment

- API: https://paysplit-api-ugkk.onrender.com
- Swagger UI: https://paysplit-api-ugkk.onrender.com/docs
- OpenAPI: https://paysplit-api-ugkk.onrender.com/openapi.json
- Health: https://paysplit-api-ugkk.onrender.com/health

The live service runs on Render (free web service `paysplit-api`) with a free Render PostgreSQL database (`paysplit-db`). `KYC_PROVIDER` is `sandbox` until Dojah sandbox keys are added.

## Deployment (Render + PostgreSQL)

1. Create a Render PostgreSQL database (or Neon) and set `DATABASE_URL`. Render and Neon may supply `postgres://` or `postgresql://`; the app rewrites those to `postgresql+psycopg://`.
2. Create a Render Web Service from this repo (Docker). `render.yaml` lists the environment variables; secrets are entered in the Render dashboard.
3. Set `PAYMENT_PROVIDER=hepaid`, `KYC_PROVIDER=dojah`, `EMAIL_PROVIDER=zeptomail` and the provider credentials.
4. Register webhooks: HePaid → `https://<app>.onrender.com/api/v1/webhooks/hepaid`; Dojah (`kyc_widget`) → `https://<app>.onrender.com/api/v1/webhooks/dojah`.

Note: Render free instances sleep when idle, which pauses the in-process scheduler. Confirmed salary still triggers splits synchronously from the webhook, and missed-run handling catches up when the service wakes.

## Provider notes

- **HePaid** has no API that credits a virtual account. In the HePaid test environment a salary is simulated by a bank transfer into the virtual account (for example from the Monnify bank simulator), confirmed by the signed `virtual_account.credited` webhook. An admin test pay-in with HePaid is therefore recorded as `pending` with the account details to pay into, and is confirmed when that webhook arrives. With the sandbox simulator the admin pay-in confirms immediately.
- **Dojah**: NIN lookup `GET /api/v1/kyc/nin`, BVN validation `GET /api/v1/kyc/bvn`, liveness `POST /api/v1/ml/liveness`. Headers: `Authorization: <secret key>` (no `Bearer`) and `AppId`. Webhooks are verified with `x-dojah-signature` (HMAC-SHA256 of the raw body with the webhook secret). Dojah sandbox test values: NIN `70123456789`, BVN `22222222222`.
