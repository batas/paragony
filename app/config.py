"""Environment-based configuration and the persistent signing secret."""

from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

_LOGGER = logging.getLogger(__name__)


@dataclass
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(os.getenv("DATA_DIR", "./data")))
    app_password: str = field(default_factory=lambda: os.getenv("APP_PASSWORD", ""))
    authentik_only: bool = field(
        default_factory=lambda: os.getenv("AUTHENTIK_ONLY", "0").strip().lower()
        in {"1", "true", "yes", "on"}
    )
    cookie_secure: bool = field(
        default_factory=lambda: os.getenv("COOKIE_SECURE", "auto").strip().lower()
    )
    public_url: str = field(
        default_factory=lambda: os.getenv("PUBLIC_URL", "https://paragony.home.sabat.biz").rstrip("/")
    )
    telegram_bot_token: str = field(default_factory=lambda: os.getenv("TELEGRAM_BOT_TOKEN", "").strip())
    telegram_allowed_chat_ids: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            part.strip()
            for part in os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "").split(",")
            if part.strip()
        )
    )
    chrome_binary: str = field(default_factory=lambda: os.getenv("CHROME_BINARY", "/usr/bin/chromium"))
    novnc_dir: str = field(default_factory=lambda: os.getenv("NOVNC_DIR", "/usr/share/novnc"))
    vnc_host: str = field(default_factory=lambda: os.getenv("VNC_HOST", "127.0.0.1"))
    vnc_port: int = field(default_factory=lambda: int(os.getenv("VNC_PORT", "5900")))
    login_timeout: int = field(default_factory=lambda: int(os.getenv("LOGIN_TIMEOUT", "300")))
    session_ttl_days: int = field(default_factory=lambda: int(os.getenv("SESSION_TTL_DAYS", "30")))
    refresh_margin_seconds: int = field(
        default_factory=lambda: int(os.getenv("REFRESH_MARGIN_SECONDS", "300"))
    )
    refresh_interval_seconds: int = field(
        default_factory=lambda: int(os.getenv("REFRESH_INTERVAL_SECONDS", "20"))
    )
    receipt_sync_enabled: bool = field(
        default_factory=lambda: os.getenv("RECEIPT_SYNC_ENABLED", "1").strip().lower()
        in {"1", "true", "yes", "on"}
    )
    receipt_sync_interval_hours: float = field(
        default_factory=lambda: float(os.getenv("RECEIPT_SYNC_INTERVAL_HOURS", "4"))
    )
    receipt_backfill_limit: int = field(
        default_factory=lambda: int(os.getenv("RECEIPT_BACKFILL_LIMIT", "24"))
    )
    receipt_max_per_sync: int = field(
        default_factory=lambda: int(os.getenv("RECEIPT_MAX_PER_SYNC", "50"))
    )
    receipt_sync_startup_delay: int = field(
        default_factory=lambda: int(os.getenv("RECEIPT_SYNC_STARTUP_DELAY", "15"))
    )
    n8n_webhook_url: str = field(default_factory=lambda: os.getenv("N8N_WEBHOOK_URL", "").strip())
    n8n_webhook_secret: str = field(
        default_factory=lambda: os.getenv("N8N_WEBHOOK_SECRET", "").strip()
    )
    gateway_url: str = field(
        default_factory=lambda: os.getenv("GATEWAY_URL", "").strip().rstrip("/")
    )
    gateway_api_key: str = field(
        default_factory=lambda: os.getenv("GATEWAY_API_KEY", "").strip()
    )
    gateway_bot: str = field(
        default_factory=lambda: os.getenv("GATEWAY_BOT", "paragony").strip()
    )
    country: str = field(default_factory=lambda: os.getenv("COUNTRY", "PL").upper())
    secret_key: str = ""

    static_dir: Path = field(init=False)
    app_secret_path: Path = field(init=False)

    def __post_init__(self) -> None:
        self.data_dir = Path(self.data_dir)
        self.static_dir = Path(__file__).resolve().parent.parent / "static"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.app_secret_path = self.data_dir / "secret.key"
        self.secret_key = self._load_or_create_secret()
        if not self.app_password and not self.authentik_only:
            _LOGGER.warning(
                "APP_PASSWORD is not set; web and Telegram login will be rejected until it is configured"
            )

    def _load_or_create_secret(self) -> str:
        env_secret = os.getenv("APP_SECRET", "").strip()
        if env_secret:
            return env_secret
        try:
            existing = self.app_secret_path.read_text(encoding="utf-8").strip()
            if existing:
                return existing
        except FileNotFoundError:
            pass
        secret = secrets.token_urlsafe(48)
        self.app_secret_path.write_text(secret, encoding="utf-8")
        try:
            os.chmod(self.app_secret_path, 0o600)
        except OSError:
            pass
        return secret

    def cookie_secure_for(self, forwarded_proto: str | None) -> bool:
        if self.cookie_secure in {"1", "true", "yes", "on"}:
            return True
        if self.cookie_secure in {"0", "false", "no", "off"}:
            return False
        proto = (forwarded_proto or "").split(",")[0].strip().lower()
        if proto:
            return proto == "https"
        return self.public_url.startswith("https://")

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token)
