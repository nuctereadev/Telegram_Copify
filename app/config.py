"""Application configuration.

Static, environment-driven configuration lives here. Runtime-tunable settings
are stored in the database (see repositories.SettingsRepository) so the admin
panel can change them without a restart.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
from pathlib import Path

from dotenv import load_dotenv

from app.file_permissions import file_flags, restrict_sensitive_path

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _data_dir() -> Path:
    raw = os.getenv("DATA_DIR")
    path = Path(raw) if raw else BASE_DIR / "data"
    path.mkdir(parents=True, exist_ok=True)
    restrict_sensitive_path(path)
    return path


class Config:
    """Process-wide configuration singleton."""

    def __init__(self) -> None:
        self.data_dir = _data_dir()
        self.sessions_dir = self.data_dir / "sessions"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        restrict_sensitive_path(self.sessions_dir)

        default_db = f"sqlite:///{(self.data_dir / 'copier.db').as_posix()}"
        self.database_url: str = os.getenv("DATABASE_URL", default_db)

        self.bot_token: str | None = os.getenv("BOT_TOKEN") or None
        # Proxy for the Bot API (HTTP CONNECT). Falls back to the ambient
        # HTTPS_PROXY/HTTP_PROXY but is read explicitly because httpx's
        # built-in env parsing breaks on some NO_PROXY values (e.g. [::1]).
        self.bot_api_proxy: str | None = (
            os.getenv("BOT_API_PROXY")
            or os.getenv("HTTPS_PROXY")
            or os.getenv("HTTP_PROXY")
            or None
        )
        # MTProto proxy for Telethon, format: host:port:secret (obfuscated MTProxy)
        self.mtproto_proxy: str | None = os.getenv("MT_PROTO_PROXY") or None
        self.api_id: int | None = int(os.environ["API_ID"]) if os.getenv("API_ID") else None
        self.api_hash: str | None = os.getenv("API_HASH") or None
        self.session_name: str = os.getenv("SESSION_NAME", "default")

        self.web_host: str = os.getenv("WEB_HOST", "127.0.0.1")
        self.web_port: int = int(os.getenv("WEB_PORT", "8000"))

        self.log_level: str = os.getenv("LOG_LEVEL", "INFO").upper()
        self.log_file: Path | None = (
            Path(os.environ["LOG_FILE"]) if os.getenv("LOG_FILE") else self.data_dir / "copier.log"
        )

        # Initial admin account for headless/bootstrap installs.
        self.admin_username: str | None = os.getenv("ADMIN_USERNAME") or None
        self.admin_password: str | None = os.getenv("ADMIN_PASSWORD") or None

        self.collector_interval: int = int(os.getenv("COLLECTOR_INTERVAL", "10"))
        self.publisher_workers: int = int(os.getenv("PUBLISHER_WORKERS", "2"))
        self.album_grace_seconds: int = int(os.getenv("ALBUM_GRACE_SECONDS", "15"))
        self.telegram_phone: str | None = os.getenv("TELEGRAM_PHONE") or None

        # Developer attribution (central, easy to update)
        self.developer_name: str = "MiAD & PARSA"
        self.developer_github: str = "https://github.com/nuctereadev"
        self.developer_github_username: str = "@nuctereadev"

    @staticmethod
    def _validate_key(value: str, source: str) -> str:
        key = value.strip()
        if len(key) < 16:
            raise ValueError(f"{source} must contain at least 16 non-empty characters")
        if not (re.fullmatch(r"[0-9a-fA-F]{64}", key) or len(key) >= 32):
            raise ValueError(f"{source} has an invalid shape")
        return key

    @property
    def secret_key(self) -> str:
        """Flask secret key. Generated once and atomically; never hardcoded."""
        env_key = os.getenv("SECRET_KEY")
        if env_key:
            return self._validate_key(env_key, "SECRET_KEY")

        key_file = self.data_dir / "secret.key"
        if key_file.exists():
            restrict_sensitive_path(key_file)
            return self._validate_key(key_file.read_text(encoding="utf-8"), "secret.key")

        key = secrets.token_hex(32)
        try:
            fd = os.open(str(key_file), file_flags(), 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(key)
                handle.flush()
                os.fsync(handle.fileno())
        except FileExistsError:
            # Another process won the race; its validated key is authoritative.
            return self._validate_key(key_file.read_text(encoding="utf-8"), "secret.key")
        restrict_sensitive_path(key_file)
        return key

    @property
    def csrf_secret_key(self) -> str:
        """Purpose-separated CSRF signing key derived from the session key."""
        env_key = os.getenv("CSRF_SECRET_KEY")
        if env_key:
            return self._validate_key(env_key, "CSRF_SECRET_KEY")
        return hashlib.sha256(f"csrf:{self.secret_key}".encode("utf-8")).hexdigest()

    @property
    def secure_cookies(self) -> bool:
        """Enable Secure cookies for non-loopback or explicitly secured installs."""
        explicit = os.getenv("SESSION_COOKIE_SECURE")
        if explicit is not None:
            return explicit.strip().lower() in {"1", "true", "yes", "on"}
        return self.web_host.strip() not in {"127.0.0.1", "localhost", "::1", ""}


config = Config()
