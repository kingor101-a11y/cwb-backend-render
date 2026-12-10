"""Environment-based application settings with fail-closed production defaults."""

from __future__ import annotations

from typing import Literal, Optional
from urllib.parse import urlparse

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


LOCAL_CORS_ORIGINS = (
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:5000",
    "http://127.0.0.1:5000",
)


class Settings(BaseSettings):
    """Load local or production settings without embedding secrets in code."""

    model_config = SettingsConfigDict(
        env_file=(".env", ".env.cwb-auth"),
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    APP_NAME: str = "카페 영수증 분석 SaaS"
    APP_VERSION: str = "1.0.0"
    APP_ENV: Literal["local", "production"] = "local"
    AUTH_MODE: Literal["local", "firebase"] = "local"
    ALLOW_LOCAL_AUTH: bool = False
    REQUIRE_FIREBASE_AUTH: bool = False
    FIREBASE_PROJECT_ID: str = "cwb-receipt"
    ADMIN_FIREBASE_UIDS: str = ""
    DEBUG: bool = False
    MOCK_GEMINI: bool = False

    HOST: str = "0.0.0.0"
    PORT: int = 8000

    # Empty: local backend/receipts.db (SQLite). Cloud: postgresql://user:pass@host/db.
    # Inject from Secret Manager; the URL contains the database password.
    DATABASE_URL: Optional[str] = Field(default=None, repr=False)

    # Comma-separated allowlists. Empty allowlists deny every Firebase user.
    ALLOWED_FIREBASE_UIDS: str = ""
    ALLOWED_FIREBASE_EMAILS: str = ""

    # GEMINI_API_KEY is the preferred name. GOOGLE_API_KEY remains a local
    # compatibility alias so the existing private .env continues to work.
    GEMINI_API_KEY: Optional[str] = Field(default=None, repr=False)
    GOOGLE_API_KEY: Optional[str] = Field(default=None, repr=False)
    GEMINI_MODEL: str = "gemini-2.5-flash"
    # "정밀 분석" button. Pro models need a paid Gemini API plan (the free tier has
    # no Pro quota), so the default is the strongest model available for free.
    # With billing enabled, set e.g. GEMINI_PRECISE_MODEL=gemini-3.1-pro-preview.
    GEMINI_PRECISE_MODEL: str = "gemini-3.8-flash"

    # Retained only for inactive legacy modules; no longer used for auth.
    SUPABASE_URL: Optional[str] = Field(default=None, repr=False)
    SUPABASE_KEY: Optional[str] = Field(default=None, repr=False)
    SUPABASE_SERVICE_KEY: Optional[str] = Field(default=None, repr=False)

    MAX_UPLOAD_SIZE: int = 10 * 1024 * 1024
    ALLOWED_EXTENSIONS: list[str] = [".jpg", ".jpeg", ".png", ".pdf"]
    TEMP_DIR: str = "temp"

    # Comma-separated. Wildcards are rejected in every environment.
    CORS_ORIGINS: str = ",".join(LOCAL_CORS_ORIGINS)

    STRIPE_SECRET_KEY: Optional[str] = Field(default=None, repr=False)
    STRIPE_WEBHOOK_SECRET: Optional[str] = Field(default=None, repr=False)
    FREE_TIER_MONTHLY_LIMIT: int = 10
    PRO_TIER_MONTHLY_LIMIT: int = 1000

    @field_validator("DEBUG", mode="before")
    @classmethod
    def normalize_external_debug_value(cls, value):
        # Flutter tooling can export DEBUG=release/debug on Windows. Treat it
        # as a mode label without ever weakening the production auth boundary.
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized == "release":
                return False
            if normalized == "debug":
                return True
        return value

    @property
    def gemini_api_key(self) -> Optional[str]:
        return self.GEMINI_API_KEY or self.GOOGLE_API_KEY

    @property
    def admin_firebase_uids(self) -> set[str]:
        return {value.strip() for value in self.ADMIN_FIREBASE_UIDS.split(",") if value.strip()}

    @property
    def allowed_firebase_uids(self) -> set[str]:
        return {value.strip() for value in self.ALLOWED_FIREBASE_UIDS.split(",") if value.strip()}

    @property
    def allowed_firebase_emails(self) -> set[str]:
        return {
            value.strip().lower()
            for value in self.ALLOWED_FIREBASE_EMAILS.split(",")
            if value.strip()
        }

    @property
    def cors_origins(self) -> list[str]:
        return [value.strip() for value in self.CORS_ORIGINS.split(",") if value.strip()]

    @model_validator(mode="after")
    def validate_security_boundary(self) -> "Settings":
        if self.FIREBASE_PROJECT_ID != "cwb-receipt":
            raise ValueError("This CWB application requires FIREBASE_PROJECT_ID=cwb-receipt")
        if "local-dev-user" in self.admin_firebase_uids:
            raise ValueError("A local development identity cannot be an administrator")
        if self.REQUIRE_FIREBASE_AUTH and (self.AUTH_MODE != "firebase" or self.ALLOW_LOCAL_AUTH):
            raise ValueError("Use Start-CWB-Firebase.cmd; local authentication is disabled")
        if self.FREE_TIER_MONTHLY_LIMIT < 0 or self.PRO_TIER_MONTHLY_LIMIT < 0:
            raise ValueError("Monthly limits cannot be negative")
        origins = self.cors_origins
        if not origins or "*" in origins:
            raise ValueError("CORS_ORIGINS must contain explicit origins; '*' is forbidden")

        parsed_origins = []
        for origin in origins:
            parsed = urlparse(origin)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.netloc
                or parsed.username is not None
                or parsed.password is not None
                or parsed.path not in {"", "/"}
                or parsed.params
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("CORS_ORIGINS contains an invalid origin")
            parsed_origins.append(parsed)

        database_url = (self.DATABASE_URL or "").strip()
        if database_url and urlparse(database_url).scheme not in {"postgres", "postgresql"}:
            raise ValueError("DATABASE_URL must be a postgresql:// URL (leave empty for local SQLite)")

        if self.APP_ENV == "production":
            # Cloud Run's filesystem is ephemeral: a local SQLite file would lose data.
            if not database_url:
                raise ValueError("production requires DATABASE_URL (PostgreSQL)")
            if self.AUTH_MODE != "firebase":
                raise ValueError("production requires AUTH_MODE=firebase")
            if self.ALLOW_LOCAL_AUTH:
                raise ValueError("ALLOW_LOCAL_AUTH must be false in production")
            if any(
                parsed.scheme != "https"
                or not parsed.hostname
                or not parsed.hostname.endswith((".web.app", ".firebaseapp.com"))
                for parsed in parsed_origins
            ):
                raise ValueError(
                    "production CORS_ORIGINS must contain only HTTPS Firebase Hosting origins"
                )
        elif any(
            parsed.hostname not in {"localhost", "127.0.0.1"}
            for parsed in parsed_origins
        ):
            raise ValueError("local CORS_ORIGINS must contain only loopback origins")
        return self


settings = Settings()


def get_settings() -> Settings:
    return settings
