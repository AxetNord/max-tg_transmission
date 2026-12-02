import hmac
import logging
import re
import traceback
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from telegram.ext import ApplicationBuilder
from telegram.request import HTTPXRequest

from bot import Relay
from config import Settings
from max_api import MaxAPI
from store import PairStore


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)


class TelegramTokenRedactionFilter(logging.Filter):
    _token_pattern = re.compile(r"\bbot\d+:[A-Za-z0-9_-]+", re.IGNORECASE)

    @classmethod
    def _redact(cls, value: str) -> str:
        return cls._token_pattern.sub("bot[REDACTED]", value)

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self._redact(record.getMessage())
        record.args = ()
        if record.exc_info:
            record.exc_text = self._redact(
                "".join(traceback.format_exception(*record.exc_info))
            )
        elif record.exc_text:
            record.exc_text = self._redact(record.exc_text)
        if record.stack_info:
            record.stack_info = self._redact(record.stack_info)
        return True


for handler in logging.getLogger().handlers:
    handler.addFilter(TelegramTokenRedactionFilter())

logger = logging.getLogger(__name__)
load_dotenv()


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings.from_env()
    store = PairStore(settings.database_path)
    store.initialize()
    max_api = MaxAPI(settings.max_token)
    telegram_builder = ApplicationBuilder().token(settings.telegram_token)
    if settings.telegram_proxy_url:
        telegram_builder = telegram_builder.request(
            HTTPXRequest(
                proxy=settings.telegram_proxy_url,
                connect_timeout=15,
                read_timeout=60,
                write_timeout=60,
                media_write_timeout=120,
            )
        )
        telegram_builder = telegram_builder.get_updates_request(
            HTTPXRequest(
                proxy=settings.telegram_proxy_url,
                connect_timeout=15,
                read_timeout=40,
                write_timeout=60,
            )
        )
    telegram = telegram_builder.build()
    relay = Relay(store, max_api, settings.telegram_admin_ids, settings.max_admin_ids)
    relay.attach_application(telegram)
    relay.install_telegram_handlers(telegram)

    initialized = False
    started = False
    polling = False
    try:
        await telegram.initialize()
        initialized = True
        await max_api.subscribe(settings.max_webhook_url, settings.max_webhook_secret)
        await telegram.start()
        started = True
        if telegram.updater is None:
            raise RuntimeError("Telegram updater is unavailable")
        await telegram.updater.start_polling()
        polling = True

        app.state.relay = relay
        app.state.webhook_secret = settings.max_webhook_secret
        logger.info("MAX webhook subscribed; Telegram polling started")
        yield
    finally:
        if polling and telegram.updater is not None:
            await telegram.updater.stop()
        if started:
            await telegram.stop()
        if initialized:
            await telegram.shutdown()
        await max_api.close()
        store.connection.close()


app = FastAPI(lifespan=lifespan)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/max/webhook")
async def max_webhook(
    request: Request,
    secret: str | None = Header(default=None, alias="X-Max-Bot-Api-Secret"),
) -> dict[str, str]:
    expected = request.app.state.webhook_secret
    if secret is None or not hmac.compare_digest(secret, expected):
        raise HTTPException(status_code=403, detail="Invalid webhook secret")
    payload = await request.json()
    await request.app.state.relay.handle_max_update(payload)
    return {"status": "ok"}
