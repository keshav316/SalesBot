from functools import lru_cache
from pathlib import Path
import secrets
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parent.parent
STORAGE_DIR = BASE_DIR / "storage" / "uploads"
STORAGE_DIR.mkdir(parents=True, exist_ok=True)


class Settings(BaseSettings):
    """Application settings loaded from .env."""

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_NAME: str = "SalesForge AI"
    APP_TAGLINE: str = "Enterprise AI Sales Assistant Platform"

    # Environment variables provided by user
    NEON_VECTOR_DATABASE: str
    GROQ_API: str
    WEBSITE_URL: str = "http://127.0.0.1:8000"
    BREVO_API_KEY: str | None = None
    BREVO_FROM_EMAIL: str | None = None  # must be a verified sender in Brevo
    BREVO_FROM_NAME: str = "SalesForge AI"

    # Optional overrides
    HUGGINGFACEHUB_API_TOKEN: str | None = None
    HF_TOKEN: str | None = None
    GEMINI_API_KEY: str | None = None
    HUGGING_FACE: str | None = None
    # Admin console sign-in (separate from normal user accounts). The short names "id" and
    # "password" are also accepted so an existing .env keeps working.
    ADMIN_ID: str | None = Field(default=None, validation_alias=AliasChoices("ADMIN_ID", "id"))
    ADMIN_PASSWORD: str | None = Field(default=None, validation_alias=AliasChoices("ADMIN_PASSWORD", "password"))
    ADMIN_PASSWORD_HASH: str | None = None  # optional Argon2 hash; preferred over a plain password
    ADMIN_SESSION_MINUTES: int = 60 * 8
    # Comma-separated emails that always have admin access (the first admin is set up this way)
    ADMIN_EMAILS: str = ""
    SECRET_KEY: str = secrets.token_hex(32)
    TOKEN_HASH_PEPPER: str = "salesforge-default-pepper-change-in-prod"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 7  # 7 days

    EMBEDDING_MODEL: str = "BAAI/bge-small-en-v1.5"
    EMBEDDING_DIM: int = 384
    GROQ_MODEL: str = "openai/gpt-oss-20b"
    GROQ_FALLBACK_MODELS: tuple[str, ...] = ("qwen/qwen3.8-27b", "openai/gpt-oss-120b")
    MAX_UPLOAD_MB: int = 20

    @property
    def admin_emails(self) -> set[str]:
        return {e.strip().lower() for e in self.ADMIN_EMAILS.split(",") if e.strip()}

    @property
    def hf_token(self) -> str | None:
        return self.HUGGING_FACE or self.HUGGINGFACEHUB_API_TOKEN or self.HF_TOKEN

    @property
    def normalized_website_url(self) -> str:
        return self.WEBSITE_URL.rstrip("/")

    @property
    def async_database_url(self) -> str:
        """Convert standard postgres:// or postgresql:// Neon URL into postgresql+asyncpg://
        while stripping query parameters unsupported by asyncpg (sslmode, channel_binding)."""
        raw = self.NEON_VECTOR_DATABASE.strip()
        if raw.startswith("postgres://"):
            raw = "postgresql://" + raw[len("postgres://") :]
        if raw.startswith("postgresql://") and "+asyncpg" not in raw:
            raw = raw.replace("postgresql://", "postgresql+asyncpg://", 1)

        parsed = urlparse(raw)
        filtered_qs = [
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=True)
            if k.lower() not in {"sslmode", "channel_binding"}
        ]
        return urlunparse(parsed._replace(query=urlencode(filtered_qs)))

    @property
    def use_ssl(self) -> bool:
        return "sslmode=disable" not in self.NEON_VECTOR_DATABASE.lower()


@lru_cache
def get_settings() -> Settings:
    return Settings()
