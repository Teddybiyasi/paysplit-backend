from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    app_name: str = "PaySplit API"
    api_prefix: str = "/api/v1"
    public_base_url: str = "http://localhost:8000"
    cors_origins: str = "http://localhost:3000"

    database_url: str = "postgresql+psycopg://paysplit:paysplit@localhost:5432/paysplit"

    jwt_secret: str = "dev-only-insecure-secret-change-me"
    access_token_minutes: int = 15
    refresh_token_days: int = 14
    email_verification_hours: int = 24
    password_reset_minutes: int = 30
    pii_encryption_key: str = ""

    admin_email: str = ""
    admin_password: str = ""

    payment_provider: str = "sandbox"
    kyc_provider: str = "sandbox"
    email_provider: str = "console"

    hepaid_base_url: str = "https://hepaid-be-dev-14573850302.europe-west1.run.app/v1"
    hepaid_secret_key: str = ""
    hepaid_webhook_secret: str = ""

    dojah_base_url: str = "https://sandbox.dojah.io"
    dojah_app_id: str = ""
    dojah_secret_key: str = ""
    dojah_webhook_secret: str = ""

    smtp_host: str = "smtp.zeptomail.com"
    smtp_port: int = 587
    smtp_security: str = "tls"
    smtp_username: str = "emailapikey"
    smtp_password: str = ""
    email_from: str = "no-reply@example.com"
    email_from_name: str = "PaySplit"

    scheduler_enabled: bool = True
    scheduler_interval_minutes: int = 5
    transfer_max_attempts: int = 3

    verified_max_transfer_kobo: int = 500_000_000

    @field_validator("database_url")
    @classmethod
    def normalize_database_url(cls, value: str) -> str:
        # Render (and many hosts) hand out postgres:// or postgresql:// URLs.
        # SQLAlchemy needs the psycopg v3 driver name in the scheme.
        if value.startswith("postgres://"):
            value = "postgresql://" + value[len("postgres://"):]
        if value.startswith("postgresql://"):
            value = "postgresql+psycopg://" + value[len("postgresql://"):]
        return value

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
