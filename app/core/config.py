from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Liora Planner API"
    secret_key: str = "change-me-in-production"
    database_url: str = f"sqlite:///{ROOT / 'planner.db'}"

    storage_backend: str = "local"
    local_storage_path: Path = ROOT / "private_uploads"

    storage_endpoint: str | None = None
    storage_bucket: str | None = None
    storage_access_key_id: str | None = None
    storage_secret_access_key: str | None = None
    storage_region: str = "auto"
    # Address browsers use for signed photo links when the API reaches storage
    # on an internal one (e.g. MinIO at http://minio:9000 behind Caddy).
    storage_public_endpoint: str | None = None

    memory_cleanup_enabled: bool = True
    memory_cleanup_interval_seconds: int = 3600
    max_photo_dimension: int = 4096
    max_photo_size_mb: int = 15
    max_photos_per_event: int = 3000
    # Events one account may own (B5). Guards a free account against abuse; raise via env if needed.
    max_events_per_account: int = 50
    # Admin session (JWT) lifetime; the panel can renew it with POST /api/admin/refresh.
    admin_token_minutes: int = 30
    # Photos processed at the same time (CPU work; the server is shared with other projects).
    photo_processing_concurrency: int = 2
    photo_processing_wait_seconds: int = 20
    uploads_enabled: bool = True
    # Upload requests per minute. The uploader sends one photo per request, two at a time. Per IP:
    # a venue Wi-Fi puts ~300 guests behind one address. Per event: ceiling for one invitation.
    uploads_per_minute: int = 600
    event_uploads_per_minute: int = 1000
    logins_per_minute: int = 10
    messages_per_minute: int = 20
    rsvps_per_minute: int = 20
    registrations_per_hour: int = 5
    signed_url_expiry_seconds: int = 300
    # None = on in production, off elsewhere.
    require_verified_email: bool | None = None

    frontend_origins: str = (
        "http://127.0.0.1:5500,http://localhost:5500,http://127.0.0.1:8000,http://localhost:8000"
    )

    admin_email: str = "admin@example.com"
    admin_password: SecretStr | None = None
    bootstrap_admin_enabled: bool = False

    seed_event_name: str = "Örnek Etkinlik"
    seed_event_token: str | None = None

    public_base_url: str | None = None
    email_backend: str = "console"
    email_from: str = "Liora <noreply@localhost>"
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_use_tls: bool = True
    # Brevo free plan: 300 e-mails a day. Crossing 80% and 100% logs an error (reaches Sentry).
    email_daily_limit: int = 300
    environment: Literal["development", "test", "production"] = "production"
    sentry_dsn: str | None = None
    rate_limit_backend: str = "memory"

    def validate_production(self) -> None:
        if self.environment != "production":
            return
        errors = []
        if (
            self.secret_key in {"change-me-in-production", "change-me-use-openssl-rand-hex-32"}
            or len(self.secret_key) < 32
        ):
            errors.append("SECRET_KEY en az 32 karakter olmalı")
        if not self.database_url.startswith("postgresql"):
            errors.append("DATABASE_URL PostgreSQL olmalı")
        if self.storage_backend != "s3" or not all(
            (
                self.storage_endpoint,
                self.storage_bucket,
                self.storage_access_key_id,
                self.storage_secret_access_key,
            )
        ):
            errors.append("özel S3/R2 ayarları eksik")
        if not self.public_base_url or not self.public_base_url.startswith("https://"):
            errors.append("PUBLIC_BASE_URL HTTPS olmalı")
        if any(not origin.startswith("https://") for origin in self.cors_origins):
            errors.append("FRONTEND_ORIGINS yalnızca HTTPS olmalı")
        if self.rate_limit_backend != "database":
            errors.append("RATE_LIMIT_BACKEND=database olmalı")
        if self.email_backend != "smtp" or not self.smtp_host:
            errors.append("EMAIL_BACKEND=smtp ve SMTP_HOST zorunlu")
        if self.bootstrap_admin_enabled:
            errors.append(
                "BOOTSTRAP_ADMIN_ENABLED üretimde kapalı olmalı; ilk yönetici app.bootstrap_admin komutuyla oluşturulmalı"
            )
        if self.admin_password is not None:
            errors.append(
                "ADMIN_PASSWORD üretimde desteklenmiyor; ilk yönetici app.bootstrap_admin komutuyla oluşturulmalı"
            )
        if errors:
            raise RuntimeError("Üretim yapılandırması geçersiz: " + "; ".join(errors))

    # Version of the terms of use / privacy texts shown at sign-up; stored with each acceptance.
    terms_version: str = "2026-12-13"

    serve_frontend: bool = True
    frontend_path: Path = ROOT.parent / "luma-frontend"

    @property
    def resolved_frontend_path(self) -> Path | None:
        if not self.serve_frontend:
            return None
        path = self.frontend_path.expanduser()
        if path.is_dir() and (path / "index.html").is_file():
            return path.resolve()
        return None

    @property
    def email_verification_required(self) -> bool:
        if self.require_verified_email is None:
            return self.environment == "production"
        return self.require_verified_email

    @property
    def max_photo_size_bytes(self) -> int:
        return self.max_photo_size_mb * 1024 * 1024

    @property
    def cors_origins(self) -> list[str]:
        return [origin.strip() for origin in self.frontend_origins.split(",") if origin.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
