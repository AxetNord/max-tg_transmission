import asyncio
import hmac
import json
import logging
import os
import re
import traceback
from contextlib import asynccontextmanager

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request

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


def _redact_max_debug_payload(value: object) -> object:
    if isinstance(value, dict):
        return {
            key: "[REDACTED]"
            if any(part in str(key).lower() for part in ("token", "url", "secret", "authorization"))
            else _redact_max_debug_payload(child)
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [_redact_max_debug_payload(item) for item in value]
    return value


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings.from_env()
    store = PairStore(settings.database_path)
    store.initialize()
    max_api = MaxAPI(settings.max_token)
    telegram_session = AiohttpSession(
        proxy=settings.telegram_proxy_url,
        timeout=60,
    )
    telegram = Bot(token=settings.telegram_token, session=telegram_session)
    dispatcher = Dispatcher()
    relay = Relay(store, max_api, settings.telegram_admin_ids, settings.max_admin_ids)
    relay.attach_bot(telegram)
    relay.install_telegram_handlers(dispatcher)

    polling_task: asyncio.Task[None] | None = None
    queue_task: asyncio.Task[None] | None = None
    try:
        await telegram.get_me()
        await max_api.subscribe(settings.max_webhook_url, settings.max_webhook_secret)
        app.state.relay = relay
        app.state.webhook_secret = settings.max_webhook_secret
        queue_task = asyncio.create_task(relay.run_queue_worker())
        polling_task = asyncio.create_task(
            dispatcher.start_polling(
                telegram,
                handle_signals=False,
                handle_as_tasks=False,
                close_bot_session=False,
            )
        )
        await asyncio.sleep(0)
        if polling_task.done():
            await polling_task
        logger.info("MAX webhook subscribed; Telegram polling started")
        yield
    finally:
        try:
            if polling_task and not polling_task.done():
                await dispatcher.stop_polling()
            if polling_task:
                await polling_task
        finally:
            if queue_task:
                queue_task.cancel()
                try:
                    await queue_task
                except asyncio.CancelledError:
                    pass
            await telegram.session.close()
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
    message = payload.get("message") if isinstance(payload, dict) else None
    logger.info(
        "Received MAX webhook: update_type=%s payload_keys=%s message_keys=%s",
        payload.get("update_type") if isinstance(payload, dict) else None,
        sorted(payload) if isinstance(payload, dict) else [],
        sorted(message) if isinstance(message, dict) else [],
    )
    if os.getenv("MAX_LOG_RAW_WEBHOOK", "").lower() in {"1", "true", "yes"}:
        logger.warning(
            "MAX webhook payload debug: %s",
            json.dumps(_redact_max_debug_payload(payload), ensure_ascii=False),
        )
    if (
        isinstance(payload, dict)
        and payload.get("update_type") == "message_created"
        and not isinstance(message, dict)
    ):
        logger.warning(
            "MAX message_created update has no message object; relay will try chat/timestamp recovery"
        )
    await request.app.state.relay.handle_max_update(payload)
    return {"status": "ok"}
