# PaySplit — Tool Choice Writeup

## Language and framework: Python 3.12 + FastAPI

FastAPI gives typed request/response validation through Pydantic v2, dependency injection (used to inject the current user, admin role, database session and provider ports), and an OpenAPI document generated from the code, which is the contract other roles build against. Async support is available, but the money paths use synchronous SQLAlchemy sessions because row locking and transactional clarity matter more here than raw concurrency. Python matches my background and has mature libraries for PDF generation, SMTP and HTTP.

## Database: PostgreSQL (Neon in deployment)

Financial correctness depends on transactions, row-level locks (`SELECT ... FOR UPDATE`), partial unique indexes and check constraints. PostgreSQL provides all of these. Partial unique indexes enforce **one split rule per wallet** and **one split rule per beneficiary** at the database level, so a race between two API requests cannot create duplicates. Check constraints enforce positive targets, priority bounds and "exactly one destination" on rules. Neon offers a free serverless Postgres with TLS, which fits the free-tools constraint.

## ORM and migrations: SQLAlchemy 2.0 + Alembic

SQLAlchemy 2.0 gives explicit control over transactions and locking without hiding SQL. Alembic keeps schema changes versioned and repeatable; the test suite applies migrations to a clean PostgreSQL database, so migrations are exercised on every test run.

## Authentication: PyJWT + Argon2

Passwords are hashed with Argon2id (`argon2-cffi`), the winner of the Password Hashing Competition, which is memory-hard and avoids bcrypt's 72-byte limit. Access tokens are short-lived JWTs. Refresh tokens are opaque random values stored only as SHA-256 hashes in a `sessions` table and rotated on every use; reusing a rotated token revokes the whole token family, and logout revokes the session so its access token stops working immediately. Password reset and email verification use single-use, expiring hashed tokens.

## Payments: HePaid (test environment)

HePaid was provided for the assessment and offers reserved virtual accounts (used as dedicated salary collection accounts), bank transfers to beneficiaries, name enquiry, integer minor-unit amounts and signed webhooks. The adapter:

- creates virtual accounts with `POST /v1/virtual-accounts`, passing the user's BVN/NIN as required by Nigerian gateways;
- sends payouts with `POST /v1/transfers`, using our own reference and the `Idempotency-Key` header so a retry cannot pay twice;
- checks transfer state with `GET /v1/transfers/{reference}` during reconciliation;
- resolves account names with `GET /v1/banks/resolve`;
- verifies webhooks with `HePaid-Signature: t=...,v1=...`, an HMAC-SHA256 over `{t}.{raw body}` with a 5-minute tolerance.

HePaid credits virtual accounts only through real (test) bank transfers, reported by `virtual_account.credited`. The design follows that: salary is confirmed by the signed webhook, never assumed.

A local sandbox payment adapter implements the same port for development and automated tests, so tests are deterministic and do not depend on network access. It is never enabled in deployment (`PAYMENT_PROVIDER=hepaid`).

## KYC: Dojah (sandbox)

Dojah is a Nigerian provider with a free sandbox and documented test values (NIN `70123456789`, BVN `22222222222`). The Nigeria adapter uses NIN lookup (`GET /api/v1/kyc/nin`), BVN validation (`GET /api/v1/kyc/bvn`, which matches name against the BVN record; Dojah notes BVN Basic/Full lookup is no longer sold to new direct-API customers) and liveness (`POST /api/v1/ml/liveness`). Overall KYC is approved only when the identity check and liveness both pass. Webhooks are verified with `x-dojah-signature`, HMAC-SHA256 of the raw body keyed with the subscription's webhook secret.

The `RegionRouter` picks the adapter from the user's country. An `InternationalKycProvider` implements the same port and maps a global provider's statuses onto `pending / in_review / approved / rejected`, showing how another region plugs in without touching the engine.

## Email: ZeptoMail SMTP

ZeptoMail credentials were provided with the brief. The adapter sends through ZeptoMail's HTTPS API (`https://api.zeptomail.com/v1.1/email`) using the brief's SMTP send-mail token, because Render free web services block outbound SMTP ports 25, 465 and 587. If the API call fails, it falls back to `smtplib` against `smtp.zeptomail.com` on port 587 (STARTTLS) or 465 (SSL). Email failures are logged and never roll back a financial transaction. A console adapter is used locally.

## Scheduling: APScheduler

APScheduler runs in-process, which is enough for a single free web instance and avoids extra infrastructure. Salary splits are event-driven (confirmed pay-in), and the scheduler covers missed runs, pending-transfer reconciliation and bounded retries. The expected salary date never triggers a split.

## Documents: ReportLab

ReportLab generates PDF receipts and statements without system dependencies, which keeps the Docker image small. CSV statements use the standard library.

## Hosting: Render + Neon

Both have free tiers. Render builds the Dockerfile and injects secrets as environment variables; Neon hosts PostgreSQL. The trade-off is that free Render instances sleep, pausing the in-process scheduler until the next request; webhook-driven splits still run synchronously.

## Architecture and trade-offs

- **Ports and adapters.** Domain services depend on `VerificationProvider`, `PaymentProvider` and `EmailProvider`. Swapping HePaid for Paystack, or Dojah for Prembly, means adding an adapter and a configuration value.
- **Double-entry ledger.** Every movement is two or more entries that sum to zero. Balances are computed from entries, so there is no separately stored balance that can drift. Pending payouts are reserved in a clearing account, so funds in flight cannot be allocated again.
- **Integer kobo and floor rounding.** Percentages are stored as basis points and rounded down, so rounding can never allocate more than is available.
- **Skip rather than partial fulfilment.** Following PRD v1.2, a rule that cannot be fully funded is skipped and recorded with its requested and available amounts.
- **Synchronous webhook processing.** Webhooks are processed within the request so the confirmation and split commit together. Provider retries are absorbed by event-id and provider-reference uniqueness.
- **In-memory rate limiting.** Simple and dependency-free, but per instance; a shared store such as Redis would be needed for multiple instances.
