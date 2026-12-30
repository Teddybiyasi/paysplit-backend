import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import select, text

from app.api.routes import admin, auth, destinations, finance, kyc, rules, webhooks
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import hash_password
from app.db.session import SessionLocal, engine
from app.models import User
from app.scheduler import start_scheduler

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
settings = get_settings()


def bootstrap_admin() -> None:
    if not settings.admin_email or not settings.admin_password:
        return
    db = SessionLocal()
    try:
        email = settings.admin_email.strip().lower()
        if db.scalar(select(User).where(User.email == email)) is None:
            db.add(User(email=email, password_hash=hash_password(settings.admin_password), first_name="PaySplit",
                        last_name="Admin", role="admin"))
            db.commit()
    finally:
        db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        bootstrap_admin()
    except Exception:
        logging.getLogger(__name__).warning("admin bootstrap skipped (database not migrated yet?)")
    scheduler = start_scheduler() if settings.app_env != "test" else None
    yield
    if scheduler:
        scheduler.shutdown(wait=False)


app = FastAPI(
    title="PaySplit API",
    version="1.0.0",
    description=(
        "PaySplit backend: authentication, KYC, dedicated salary collection accounts, wallets, beneficiaries, "
        "split rules, automatic and manual splits, double-entry ledger, receipts, statements and admin tooling. "
        "All money amounts are integer kobo."
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(AppError)
async def app_error_handler(_: Request, exc: AppError):
    return JSONResponse(status_code=exc.status_code,
                        content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}})


@app.exception_handler(RequestValidationError)
async def validation_handler(_: Request, exc: RequestValidationError):
    errors = [{"loc": [str(x) for x in e.get("loc", [])], "msg": e.get("msg"), "type": e.get("type")} for e in exc.errors()]
    return JSONResponse(status_code=422, content={"error": {"code": "validation_error", "message": "Invalid request",
                                                           "details": {"errors": errors}}})


prefix = settings.api_prefix
for r in (auth.router, kyc.router, kyc.accounts, destinations.wallets, destinations.beneficiaries, rules.router,
          finance.splits, finance.dashboard, finance.txns, finance.notes, webhooks.router, admin.router):
    app.include_router(r, prefix=prefix)


@app.get("/health", tags=["Health"])
def health():
    db_ok = True
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception:
        db_ok = False
    return {"status": "ok" if db_ok else "degraded", "database": "ok" if db_ok else "unavailable"}


@app.get("/", include_in_schema=False)
def root():
    return {"name": "PaySplit API", "docs": "/docs", "health": "/health"}
