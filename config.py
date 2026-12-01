import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit


def _parse_ids(value: str, name: str) -> frozenset[int]:
    try:
        ids = frozenset(int(item.strip()) for item in value.split(",") if item.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a comma-separated list of numeric IDs") from exc
    if not ids:
        raise ValueError(f"{name} must contain at least one administrator ID")
    return ids


@dataclass(frozen=True)
class Settings:
    telegram_token: str
    telegram_proxy_url: str | None
    max_token: str
    max_webhook_url: str
    max_webhook_secret: str
    telegram_admin_ids: frozenset[int]
    max_admin_ids: frozenset[int]
    database_path: str

    @classmethod
    def from_env(cls) -> "Settings":
        required = (
            "TELEGRAM_BOT_TOKEN",
            "MAX_BOT_TOKEN",
            "MAX_WEBHOOK_URL",
            "MAX_WEBHOOK_SECRET",
            "TELEGRAM_ADMIN_IDS",
            "MAX_ADMIN_IDS",
        )
        missing = [name for name in required if not os.getenv(name)]
        if missing:
            raise ValueError(f"Missing required environment variables: {', '.join(missing)}")

        webhook_url = os.environ["MAX_WEBHOOK_URL"]
        if not webhook_url.startswith("https://") or not webhook_url.endswith("/max/webhook"):
            raise ValueError("MAX_WEBHOOK_URL must be HTTPS and end with /max/webhook")
        webhook_secret = os.environ["MAX_WEBHOOK_SECRET"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{5,256}", webhook_secret):
            raise ValueError("MAX_WEBHOOK_SECRET must be 5–256 characters using only letters, digits, _ or -")

        proxy_url = os.getenv("TELEGRAM_PROXY_URL") or None
        if proxy_url:
            proxy = urlsplit(proxy_url)
            if proxy.scheme not in {"http", "https", "socks5"} or not proxy.hostname:
                raise ValueError("TELEGRAM_PROXY_URL must be an http(s):// or socks5:// proxy URL")

        return cls(
            telegram_token=os.environ["TELEGRAM_BOT_TOKEN"],
            telegram_proxy_url=proxy_url,
            max_token=os.environ["MAX_BOT_TOKEN"],
            max_webhook_url=webhook_url,
            max_webhook_secret=webhook_secret,
            telegram_admin_ids=_parse_ids(os.environ["TELEGRAM_ADMIN_IDS"], "TELEGRAM_ADMIN_IDS"),
            max_admin_ids=_parse_ids(os.environ["MAX_ADMIN_IDS"], "MAX_ADMIN_IDS"),
            database_path=os.getenv("DATABASE_PATH", "relay.sqlite3"),
        )
