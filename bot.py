import asyncio
import base64
import hashlib
import json
import logging
import mimetypes
import os
import re
import time
from dataclasses import dataclass
from io import BytesIO
from typing import Any

import httpx
from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, Message
from PIL import Image, UnidentifiedImageError

from max_api import MaxAPI
from store import Endpoint, PairStore


MAX_TEXT_LIMIT = 3900
MAX_FILE_SIZE = 20 * 1024 * 1024
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TelegramMedia:
    file_id: str
    filename: str
    max_type: str
    mime_type: str


def telegram_media(message: Any) -> TelegramMedia | None:
    if message.photo:
        return TelegramMedia(message.photo[-1].file_id, "photo.jpg", "image", "image/jpeg")
    animation = getattr(message, "animation", None)
    if animation:
        filename = os.path.basename(
            (getattr(animation, "file_name", None) or "animation.mp4").replace("\\", "/")
        )[:200]
        mime_type = getattr(animation, "mime_type", None) or mimetypes.guess_type(filename)[0] or "video/mp4"
        extension = os.path.splitext(filename)[1].lower()
        max_type = "video" if extension == ".mp4" else "image" if extension == ".gif" else "file"
        return TelegramMedia(animation.file_id, filename, max_type, mime_type)
    for attribute, kind, fallback_name, fallback_type in (
        ("video", "video", "video.mp4", "video/mp4"),
        ("audio", "audio", "audio.mp3", "audio/mpeg"),
        ("voice", "audio", "voice.ogg", "audio/ogg"),
        ("video_note", "video", "video-note.mp4", "video/mp4"),
        ("document", "file", "document.bin", "application/octet-stream"),
    ):
        item = getattr(message, attribute, None)
        if item:
            filename = os.path.basename((getattr(item, "file_name", None) or fallback_name).replace("\\", "/"))
            mime_type = getattr(item, "mime_type", None) or mimetypes.guess_type(filename)[0] or fallback_type
            return TelegramMedia(item.file_id, filename[:200], kind, mime_type)
    sticker = getattr(message, "sticker", None)
    if sticker and not getattr(sticker, "is_animated", False) and not getattr(sticker, "is_video", False):
        return TelegramMedia(sticker.file_id, "sticker.webp", "file", "image/webp")
    return None


def split_text(text: str, limit: int = MAX_TEXT_LIMIT) -> list[str]:
    if not text:
        return []
    chunks: list[str] = []
    while len(text) > limit:
        split_at = text.rfind("\n", 0, limit)
        if split_at < limit // 2:
            split_at = text.rfind(" ", 0, limit)
        if split_at < limit // 2:
            cut_at = limit
        else:
            cut_at = split_at + 1
        chunks.append(text[:cut_at])
        text = text[cut_at:]
    if text:
        chunks.append(text)
    return chunks


def _nested_message_text(value: Any) -> str:
    if isinstance(value, dict):
        for key in ("text", "caption"):
            text = value.get(key)
            if isinstance(text, str) and text.strip():
                return text
        for child in value.values():
            text = _nested_message_text(child)
            if text:
                return text
    elif isinstance(value, list):
        for child in value:
            text = _nested_message_text(child)
            if text:
                return text
    return ""


def _max_message_text(body: dict[str, Any]) -> str:
    text = body.get("text") or body.get("caption")
    if isinstance(text, str) and text.strip():
        return text

    for key in ("forward", "forwarded_message", "forwarded_messages"):
        forwarded_text = _nested_message_text(body.get(key))
        if forwarded_text:
            return forwarded_text

    attachments = body.get("attachments") or []
    if isinstance(attachments, list):
        for attachment in attachments:
            if not isinstance(attachment, dict):
                continue
            attachment_type = str(attachment.get("type", "")).lower()
            if "forward" not in attachment_type and attachment_type != "message":
                continue
            forwarded_text = _nested_message_text(attachment.get("payload", attachment))
            if forwarded_text:
                return forwarded_text
    return ""


def _combined_message_text(*bodies: dict[str, Any]) -> str:
    texts: list[str] = []
    for body in bodies:
        text = _max_message_text(body)
        if text and text not in texts:
            texts.append(text)
    return "\n".join(texts)


def _attachment_shapes(body: Any) -> list[str]:
    if not isinstance(body, dict):
        return []
    attachments = body.get("attachments")
    if not isinstance(attachments, list):
        return []
    shapes: list[str] = []
    for attachment in attachments:
        if not isinstance(attachment, dict):
            shapes.append(type(attachment).__name__)
            continue
        raw_payload = attachment.get("payload")
        payload = raw_payload if isinstance(raw_payload, dict) else {}
        metadata = {
            key: payload[key]
            for key in ("width", "height", "duration", "is_round", "is_video_note")
            if key in payload
        }
        shapes.append(
            f"{attachment.get('type', 'unknown')}"
            f"(keys={','.join(sorted(attachment))};"
            f"payload_keys={','.join(sorted(payload))};metadata={metadata})"
        )
    return shapes


def _normalize_telegram_image(
    content: bytes, filename: str, mime_type: str
) -> tuple[bytes, str, str]:
    extension = os.path.splitext(filename)[1].lower()
    if extension in {".jpg", ".jpeg", ".png", ".gif"} and mime_type != "image/webp":
        return content, filename, mime_type
    try:
        with Image.open(BytesIO(content)) as image:
            preserve_alpha = "A" in image.getbands() or "transparency" in image.info
            image_format = "PNG" if preserve_alpha else "JPEG"
            output = BytesIO()
            if preserve_alpha:
                image.convert("RGBA").save(output, format=image_format, optimize=True)
                extension = ".png"
                mime_type = "image/png"
            else:
                image.convert("RGB").save(
                    output, format=image_format, quality=90, optimize=True
                )
                extension = ".jpg"
                mime_type = "image/jpeg"
    except (UnidentifiedImageError, OSError):
        return content, filename, mime_type
    return output.getvalue(), f"{os.path.splitext(filename)[0]}{extension}", mime_type


class Relay:
    def __init__(
        self,
        store: PairStore,
        max_api: MaxAPI,
        telegram_admin_ids: frozenset[int],
        max_admin_ids: frozenset[int],
    ) -> None:
        self.store = store
        self.max_api = max_api
        self.telegram_admin_ids = telegram_admin_ids
        self.max_admin_ids = max_admin_ids
        self._queue_lock = asyncio.Lock()

    def install_telegram_handlers(self, dispatcher: Dispatcher) -> None:
        dispatcher.message.register(self.telegram_help, Command("start", "help"))
        dispatcher.message.register(self.telegram_id, Command("id"))
        dispatcher.message.register(self.telegram_pair, Command("pair"))
        dispatcher.message.register(self.telegram_connect, Command("connect"))
        dispatcher.message.register(self.telegram_status, Command("status"))
        dispatcher.message.register(self.telegram_disconnect, Command("disconnect"))
        dispatcher.message.register(self.telegram_queue, Command("queue"))
        dispatcher.message.register(self.telegram_queue_delete, Command("queue_delete"))
        dispatcher.message.register(
            self.telegram_message,
            ~Command(re.compile(r".+"), ignore_mention=True),
        )

    async def telegram_help(self, message: Message) -> None:
        await message.reply(
            "Пересылка MAX ↔ Telegram.\n"
            "/pair — создать одноразовый токен в этом чате\n"
            "/connect <токен> — связать этот чат с токеном из другого мессенджера\n"
            "/status — проверить связь\n"
            "/disconnect — отключить связь\n"
            "/queue — очередь недоставленных сообщений (администратор)\n"
            "/queue_delete <id> — удалить элемент очереди (администратор)\n"
            "/id — показать ваш ID для настройки администраторов"
        )

    async def telegram_id(self, message: Message) -> None:
        if message.from_user:
            await message.reply(f"Ваш Telegram ID: {message.from_user.id}")

    async def telegram_pair(self, message: Message) -> None:
        if not self._telegram_is_admin(message):
            await self._admin_denied(message)
            return
        endpoint = self._telegram_endpoint(message)
        token = self.store.create_token(endpoint)
        await message.reply(
            f"Токен: {token}\nОтправьте в MAX: /connect {token}\n"
            "Токен действует 15 минут и используется один раз."
        )

    async def telegram_connect(self, message: Message) -> None:
        if not self._telegram_is_admin(message):
            await self._admin_denied(message)
            return
        endpoint = self._telegram_endpoint(message)
        command = (message.text or "").split(maxsplit=1)
        token = command[1].split(maxsplit=1)[0] if len(command) > 1 else ""
        if not re.fullmatch(r"[A-Fa-f0-9]{8}", token):
            await message.reply("Использование: /connect <8-значный токен>")
            return
        if self.store.connect(token, endpoint) is None:
            await message.reply("Токен недействителен, истёк или создан в Telegram. Создайте новый токен в MAX.")
            return
        await message.reply("Чаты связаны. Сообщения будут пересылаться в обе стороны.")

    async def telegram_status(self, message: Message) -> None:
        if not self._telegram_is_admin(message):
            await self._admin_denied(message)
            return
        endpoint = self._telegram_endpoint(message)
        await message.reply(
            "Чат связан с MAX." if self.store.peer_for(endpoint) else "Этот чат пока не связан."
        )

    async def telegram_disconnect(self, message: Message) -> None:
        if not self._telegram_is_admin(message):
            await self._admin_denied(message)
            return
        endpoint = self._telegram_endpoint(message)
        removed = self.store.disconnect(endpoint)
        await message.reply("Связь отключена." if removed else "У этого чата нет связи.")

    async def telegram_queue(self, message: Message) -> None:
        if not self._telegram_is_admin(message):
            await self._admin_denied(message)
            return
        await message.reply(self._format_queue())

    async def telegram_queue_delete(self, message: Message) -> None:
        if not self._telegram_is_admin(message):
            await self._admin_denied(message)
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) != 2 or not parts[1].isdigit():
            await message.reply("Использование: /queue_delete <id>")
            return
        deleted = self.store.delete_queue_item(int(parts[1]))
        await message.reply("Элемент очереди удалён." if deleted else "Элемент очереди не найден.")

    async def telegram_message(self, message: Message, bot: Bot) -> None:
        source_message_id = f"{message.chat.id}:{message.message_id}"
        if self.store.was_delivered("telegram", source_message_id):
            return
        endpoint = self._telegram_endpoint(message)
        peer = self.store.peer_for(endpoint)
        if peer is None:
            return
        sender = message.from_user.full_name if message.from_user else "Пользователь Telegram"
        content = message.text or message.caption or ""
        relay_text = f"[Telegram: {sender}]\n{content}".rstrip()
        media = telegram_media(message)
        if media:
            telegram_file = await bot.get_file(media.file_id, request_timeout=60)
            if telegram_file.file_size and telegram_file.file_size > MAX_FILE_SIZE:
                await message.reply("Файл больше лимита пересылки (20 MiB) и не был отправлен.")
                return
            if not telegram_file.file_path:
                raise RuntimeError("Telegram API returned no file path")
            downloaded_file = await bot.download_file(telegram_file.file_path, timeout=120)
            if downloaded_file is None:
                raise RuntimeError("Telegram API returned no downloaded file")
            data = downloaded_file.read()
            if len(data) > MAX_FILE_SIZE:
                await message.reply("Файл больше лимита пересылки (20 MiB) и не был отправлен.")
                return
            await self._enqueue_delivery(
                "telegram",
                source_message_id,
                peer,
                relay_text,
                [{
                    "type": media.max_type,
                    "filename": media.filename,
                    "content_type": media.mime_type,
                    "content": data,
                }],
            )
            return
        if not content:
            content = self._telegram_attachment_label(message)
            if not content:
                return
            relay_text = f"[Telegram: {sender}]\n{content}"
        await self._enqueue_delivery("telegram", source_message_id, peer, relay_text)

    async def handle_max_update(self, payload: dict[str, Any]) -> None:
        if payload.get("update_type") != "message_created":
            return
        message = payload.get("message")
        if not isinstance(message, dict):
            await self._recover_missing_max_message(payload)
            return
        sender = message.get("sender") or {}
        raw_body = message.get("body")
        raw_link = message.get("link")
        linked_body = raw_link.get("message") if isinstance(raw_link, dict) else None
        logger.info(
            "MAX message shape: update=%s message_keys=%s body_is_null=%s body_keys=%s "
            "link_type=%s link_message_keys=%s body_attachments=%s linked_attachments=%s sender_is_bot=%s",
            payload.get("update_type"),
            sorted(message),
            raw_body is None,
            sorted(raw_body) if isinstance(raw_body, dict) else [],
            raw_link.get("type") if isinstance(raw_link, dict) else None,
            sorted(linked_body) if isinstance(linked_body, dict) else [],
            _attachment_shapes(raw_body),
            _attachment_shapes(linked_body),
            sender.get("is_bot"),
        )
        if sender.get("is_bot"):
            return
        recipient = message.get("recipient") or {}
        if recipient.get("chat_type") == "dialog":
            sender_id = sender.get("user_id")
            if not sender_id:
                return
            endpoint = Endpoint("max", int(sender_id), "user")
        else:
            chat_id = recipient.get("chat_id") or payload.get("chat_id")
            if not chat_id:
                return
            endpoint = Endpoint("max", int(chat_id), "chat")

        body = message.get("body") or {}
        message_id = str(body.get("mid", ""))
        source_message_id = message_id or str(message.get("mid") or "")
        if not source_message_id:
            encoded_update = json.dumps(payload, sort_keys=True, ensure_ascii=False)
            source_message_id = hashlib.sha256(encoded_update.encode()).hexdigest()
        if self.store.was_delivered("max", source_message_id):
            return
        message_link = message.get("link") or {}
        is_forwarded = isinstance(message_link, dict) and message_link.get("type") == "forward"
        forwarded_body = message_link.get("message") if is_forwarded else None
        content_body = forwarded_body if isinstance(forwarded_body, dict) else body
        text = _combined_message_text(body, content_body)
        command = text.strip().split(maxsplit=1)
        command_name = command[0].split("@", maxsplit=1)[0].lower() if command else ""
        if is_forwarded:
            command_name = ""
        if command_name == "/id":
            await self._send_to_max(endpoint, f"Ваш MAX ID: {sender.get('user_id', 'неизвестен')}")
            self.store.mark_delivered("max", source_message_id)
            return
        if command_name in {
            "/help", "/start", "/pair", "/connect", "/status", "/disconnect",
            "/queue", "/queue_delete",
        }:
            await self._handle_max_command(endpoint, sender, command_name, command[1] if len(command) > 1 else "")
            self.store.mark_delivered("max", source_message_id)
            return
        peer = self.store.peer_for(endpoint)
        if peer is None:
            return
        sender_name = " ".join(
            part for part in (sender.get("first_name"), sender.get("last_name")) if part
        ) or "Пользователь MAX"
        relay_text = f"[MAX: {sender_name}]\n{text}".rstrip()
        attachments = content_body.get("attachments") or body.get("attachments") or []
        media_attachments = [
            item for item in attachments
            if isinstance(item, dict) and item.get("type") in {"image", "video", "audio", "file"}
        ]
        attachment_message_id = str(content_body.get("mid") or message_id)
        needs_refresh = any(
            not self._find_media_url(item.get("payload") or {})
            and not (
                item.get("type") == "video"
                and isinstance((item.get("payload") or {}).get("token"), str)
            )
            for item in media_attachments
        )
        if media_attachments and attachment_message_id and needs_refresh:
            try:
                refreshed = await self.max_api.get_message(attachment_message_id)
            except httpx.HTTPStatusError as error:
                if error.response.status_code != 404:
                    raise
                logger.warning(
                    "MAX original message is unavailable; using attachment data from webhook"
                )
            else:
                refreshed_body = refreshed.get("body") or refreshed
                refreshed_attachments = refreshed_body.get("attachments") or []
                if len(refreshed_attachments) == len(attachments):
                    attachments = refreshed_attachments

        transferred = 0
        sent_media = 0
        media_to_deliver: list[dict[str, Any]] = []
        skipped: list[str] = []
        for index, item in enumerate(attachments):
            if not isinstance(item, dict):
                continue
            media_type = item.get("type")
            if str(media_type).lower() in {"forward", "forwarded_message", "message"}:
                continue
            if media_type not in {"image", "video", "audio", "file"}:
                skipped.append(str(media_type or "неизвестное"))
                continue
            raw_payload = item.get("payload")
            payload = raw_payload if isinstance(raw_payload, dict) else {}
            video_details: dict[str, Any] = {}
            if media_type == "video" and isinstance(payload.get("token"), str):
                video_details = await self.max_api.get_video_details(payload["token"])
                url = self.max_api.video_url_from_details(video_details)
            else:
                url = self._find_media_url(payload)
            if not url:
                skipped.append(str(media_type))
                continue
            provided_filename = payload.get("name") or payload.get("filename") or item.get("filename")
            filename = self._max_filename(payload, media_type, index, item.get("filename"))
            mime_type = (
                payload.get("content_type")
                or payload.get("mime_type")
                or mimetypes.guess_type(filename)[0]
                or "application/octet-stream"
            )
            try:
                content, downloaded_type = await self.max_api.download_media(
                    url, MAX_FILE_SIZE - transferred
                )
            except ValueError:
                skipped.append(filename)
                continue
            if downloaded_type:
                mime_type = downloaded_type
                if not provided_filename and media_type in {"image", "video", "audio"}:
                    extension = mimetypes.guess_extension(downloaded_type, strict=False)
                    if extension:
                        filename = f"{media_type}{extension}"
            transferred += len(content)
            media_to_deliver.append({
                "type": media_type,
                "filename": filename,
                "content_type": mime_type,
                "content": content,
                "video_note": media_type == "video" and (
                    message.get("_relay_recovered_empty_update") is True
                    or self._is_video_note(payload, video_details)
                ),
            })
            sent_media += 1

        after_text: list[str] = []
        if skipped:
            suffix = ", ".join(skipped)
            notice = f"[Не удалось переслать вложения MAX: {suffix}]"
            if media_to_deliver:
                after_text.append(notice)
            else:
                relay_text = f"{relay_text}\n{notice}".strip()
        if media_to_deliver or relay_text:
            await self._enqueue_delivery(
                "max", source_message_id, peer, relay_text, media_to_deliver, after_text
            )

    async def _recover_missing_max_message(self, update: dict[str, Any]) -> None:
        try:
            event_timestamp = int(update["timestamp"])
        except (KeyError, TypeError, ValueError):
            logger.warning("Cannot recover MAX message_created update without a valid timestamp")
            return
        if event_timestamp < 1_000_000_000_000:
            event_timestamp *= 1000

        endpoints = [
            endpoint
            for endpoint in self.store.paired_max_endpoints()
            if endpoint.kind == "chat"
        ]
        if not endpoints:
            logger.warning("Cannot recover empty MAX update: no paired MAX group chats")
            return

        candidates: dict[tuple[int, str], dict[str, Any]] = {}
        for endpoint in endpoints:
            try:
                messages = await self.max_api.get_messages(endpoint.endpoint_id, count=100)
            except Exception as error:
                logger.warning(
                    "Could not inspect MAX chat %s for empty update: %s",
                    endpoint.endpoint_id,
                    error,
                )
                continue
            scanned: list[tuple[int, list[str], bool]] = []
            for message in messages:
                message_sender = message.get("sender") or {}
                if message_sender.get("is_bot"):
                    continue
                message_timestamp = message.get("timestamp")
                if not isinstance(message_timestamp, (int, float)):
                    continue
                time_delta = abs(int(message_timestamp) - event_timestamp)
                body = message.get("body") or {}
                attachments = body.get("attachments") or []
                attachment_types = [
                    str(item.get("type", "unknown"))
                    for item in attachments
                    if isinstance(item, dict)
                ]
                is_video = "video" in attachment_types
                scanned.append((time_delta, attachment_types, is_video))
                if time_delta > 5000 or not is_video:
                    continue
                recipient = message.get("recipient") or {}
                if str(recipient.get("chat_id")) != str(endpoint.endpoint_id):
                    continue
                message_id = str(body.get("mid") or message.get("mid") or "")
                if message_id:
                    candidates[(endpoint.endpoint_id, message_id)] = message
            nearest = sorted(scanned, key=lambda item: item[0])[:3]
            logger.info(
                "MAX recovery scan: chat=%s messages=%s nearest=%s video_within_5s=%s",
                endpoint.endpoint_id,
                len(messages),
                nearest,
                sum(1 for delta, _types, is_video in scanned if delta <= 5000 and is_video),
            )

        if len(candidates) != 1:
            candidates.clear()
            for endpoint in endpoints:
                try:
                    messages = await self.max_api.get_messages(
                        endpoint.endpoint_id,
                        count=100,
                        from_timestamp=event_timestamp - 5000,
                        to_timestamp=event_timestamp + 5000,
                    )
                except Exception as error:
                    logger.warning(
                        "Could not query MAX chat %s by event time: %s",
                        endpoint.endpoint_id,
                        error,
                    )
                    continue
                for message in messages:
                    message_sender = message.get("sender") or {}
                    message_timestamp = message.get("timestamp")
                    if message_sender.get("is_bot") or not isinstance(message_timestamp, (int, float)):
                        continue
                    if abs(int(message_timestamp) - event_timestamp) > 5000:
                        continue
                    recipient = message.get("recipient") or {}
                    if str(recipient.get("chat_id")) != str(endpoint.endpoint_id):
                        continue
                    body = message.get("body") or {}
                    attachments = body.get("attachments") or []
                    if not any(
                        isinstance(item, dict) and item.get("type") == "video"
                        for item in attachments
                    ):
                        continue
                    message_id = str(body.get("mid") or message.get("mid") or "")
                    if message_id:
                        candidates[(endpoint.endpoint_id, message_id)] = message
                logger.info(
                    "MAX timestamp recovery scan: chat=%s messages=%s candidates=%s",
                    endpoint.endpoint_id,
                    len(messages),
                    sum(1 for chat_id, _ in candidates if chat_id == endpoint.endpoint_id),
                )

        if len(candidates) != 1:
            logger.warning(
                "Could not uniquely recover empty MAX message_created update: %s video candidates",
                len(candidates),
            )
            return
        recovered_message = dict(next(iter(candidates.values())))
        recovered_message["_relay_recovered_empty_update"] = True
        logger.info("Recovered one MAX video message by chat and timestamp")
        await self.handle_max_update({
            "update_type": "message_created",
            "timestamp": update["timestamp"],
            "message": recovered_message,
        })

    async def _enqueue_delivery(
        self,
        source_platform: str,
        source_message_id: str,
        destination: Endpoint,
        text: str,
        media: list[dict[str, Any]] | None = None,
        after_text: list[str] | None = None,
    ) -> int:
        encoded_media = [
            {
                "type": item["type"],
                "filename": item["filename"],
                "content_type": item["content_type"],
                "content": base64.b64encode(item["content"]).decode("ascii"),
                "video_note": bool(item.get("video_note", False)),
            }
            for item in media or []
        ]
        item_id = self.store.enqueue_delivery(
            source_platform,
            source_message_id,
            destination,
            {"text": text, "media": encoded_media, "after_text": after_text or []},
        )
        await self._process_queue_item(item_id)
        return item_id

    async def _process_queue_item(self, item_id: int) -> bool:
        async with self._queue_lock:
            item = self.store.queue_item(item_id)
            if item is None:
                return True
            if int(item["next_attempt_at"]) > int(time.time()):
                return False
            payload = item["payload"]
            media = [
                {
                    **entry,
                    "content": base64.b64decode(entry["content"]),
                }
                for entry in payload["media"]
            ]
            destination = Endpoint(
                str(item["destination_platform"]),
                int(item["destination_id"]),
                str(item["destination_kind"]),
            )
            try:
                if destination.platform == "max":
                    await self._send_to_max(destination, payload["text"], media)
                elif media:
                    for index, entry in enumerate(media):
                        await self._send_max_file_to_telegram(
                            destination,
                            entry["type"],
                            entry["filename"],
                            entry["content_type"],
                            entry["content"],
                            payload["text"] if index == 0 else "",
                            bool(entry.get("video_note", False)),
                        )
                elif payload["text"]:
                    await self._send_to_telegram(destination, payload["text"])
                for extra_text in payload["after_text"]:
                    await self._send_to_telegram(destination, extra_text)
            except Exception as error:
                delay = min(3600, 5 * (2 ** min(int(item["attempts"]), 9)))
                error_text = str(error)
                if isinstance(error, httpx.HTTPStatusError) and error.response.text:
                    error_text = f"{error_text}: {error.response.text}"
                self.store.record_queue_failure(item_id, error_text, delay)
                logger.exception("Queued delivery %s failed; retrying in %s seconds", item_id, delay)
                return False
            self.store.complete_queue_item(item_id)
            logger.info("Queued delivery %s completed", item_id)
            return True

    async def run_queue_worker(self) -> None:
        while True:
            try:
                for item_id in self.store.due_queue_item_ids():
                    await self._process_queue_item(item_id)
            except Exception:
                logger.exception("Message queue worker failed")
            await asyncio.sleep(5)

    def _format_queue(self) -> str:
        items = self.store.queued_deliveries(limit=8)
        if not items:
            return "Очередь сообщений пуста."
        lines = [f"Очередь сообщений ({len(items)} показано):"]
        for item in items:
            payload = item["payload"]
            preview = " ".join(str(payload.get("text") or "").split())[:100]
            media_count = len(payload.get("media") or [])
            if media_count:
                preview = f"{preview} [{media_count} влож.]".strip()
            line = (
                f"#{item['id']} {item['source_platform']} → "
                f"{item['destination_platform']}:{item['destination_id']} "
                f"(попыток: {item['attempts']})"
            )
            if preview:
                line += f"\n{preview}"
            if item["last_error"]:
                error = " ".join(str(item["last_error"]).split())[:140]
                line += f"\nОшибка: {error}"
            lines.append(line)
        lines.append("Удалить: /queue_delete <id>")
        return "\n\n".join(lines)[:MAX_TEXT_LIMIT]

    @staticmethod
    def _is_video_note(
        payload: dict[str, Any], video_details: dict[str, Any]
    ) -> bool:
        for value in (payload, video_details):
            if value.get("is_round") is True or value.get("is_video_note") is True:
                return True
        return False

    async def _handle_max_command(
        self, endpoint: Endpoint, sender: dict[str, Any], command: str, argument: str
    ) -> None:
        sender_id = sender.get("user_id")
        if not sender_id or int(sender_id) not in self.max_admin_ids:
            await self._send_to_max(endpoint, "Команда доступна только администраторам.")
            return
        response: str
        if command in {"/start", "/help"}:
            response = (
                "Пересылка MAX ↔ Telegram.\n"
                "/pair — создать одноразовый токен в этом чате\n"
                "/connect <токен> — связать этот чат с токеном из Telegram\n"
                "/status — проверить связь\n"
                "/disconnect — отключить связь\n"
                "/queue — очередь недоставленных сообщений (администратор)\n"
                "/queue_delete <id> — удалить элемент очереди (администратор)\n"
                "/id — показать ваш ID для настройки администраторов"
            )
        elif command == "/pair":
            token = self.store.create_token(endpoint)
            response = f"Токен: {token}\nОтправьте в Telegram: /connect {token}\nТокен действует 15 минут."
        elif command == "/connect":
            token = argument.strip().split(maxsplit=1)[0] if argument.strip() else ""
            if not re.fullmatch(r"[A-Fa-f0-9]{8}", token):
                response = "Использование: /connect <8-значный токен>"
            elif self.store.connect(token, endpoint) is None:
                response = "Токен недействителен, истёк или создан в MAX. Создайте новый токен в Telegram."
            else:
                response = "Чаты связаны. Сообщения будут пересылаться в обе стороны."
        elif command == "/status":
            response = "Чат связан с Telegram." if self.store.peer_for(endpoint) else "Этот чат пока не связан."
        elif command == "/queue":
            response = self._format_queue()
        elif command == "/queue_delete":
            item_id = argument.strip()
            if not item_id.isdigit():
                response = "Использование: /queue_delete <id>"
            elif self.store.delete_queue_item(int(item_id)):
                response = "Элемент очереди удалён."
            else:
                response = "Элемент очереди не найден."
        else:
            removed = self.store.disconnect(endpoint)
            response = "Связь отключена." if removed else "У этого чата нет связи."
        await self._send_to_max(endpoint, response)

    async def _send_to_max(
        self,
        endpoint: Endpoint,
        text: str,
        media: list[dict[str, Any]] | None = None,
    ) -> None:
        attachments: list[dict[str, object]] = []
        for item in media or []:
            token = await self.max_api.upload_media(
                item["type"],
                item["filename"],
                item["content"],
                item["content_type"],
            )
            attachments.append({"type": item["type"], "payload": {"token": token}})
        chunks = split_text(text)
        sent = False
        if attachments:
            first_chunk = chunks.pop(0) if chunks else ""
            await self.max_api.send_message(
                endpoint.endpoint_id,
                endpoint.kind,
                first_chunk,
                attachments,
            )
            sent = True
        for index, chunk in enumerate(chunks):
            if sent or index:
                await asyncio.sleep(0.55)
            await self.max_api.send_text(endpoint.endpoint_id, endpoint.kind, chunk)
            sent = True

    async def _send_to_telegram(self, endpoint: Endpoint, text: str) -> None:
        # Telegram's API limit is higher than MAX's, so the same safe chunk size works.
        bot = self.telegram_bot
        for chunk in split_text(text):
            await bot.send_message(chat_id=endpoint.endpoint_id, text=chunk)

    async def _send_max_file_to_telegram(
        self,
        endpoint: Endpoint,
        media_type: str,
        filename: str,
        mime_type: str,
        content: bytes,
        caption: str,
        video_note: bool = False,
    ) -> None:
        bot = self.telegram_bot
        if media_type == "image":
            content, filename, mime_type = _normalize_telegram_image(
                content, filename, mime_type
            )
        upload = BufferedInputFile(content, filename=filename)
        if media_type == "video" and video_note:
            await bot.send_video_note(
                chat_id=endpoint.endpoint_id,
                video_note=upload,
                request_timeout=120,
            )
            if caption:
                await self._send_to_telegram(endpoint, caption)
            return
        caption_length = len(caption.encode("utf-16-le")) // 2
        send_caption = caption if caption_length <= 1024 else None
        extension = os.path.splitext(filename)[1].lower()
        if media_type == "image" and extension == ".gif":
            await bot.send_animation(
                chat_id=endpoint.endpoint_id,
                animation=upload,
                caption=send_caption,
                request_timeout=120,
            )
        elif media_type == "image" and (
            extension in {".jpg", ".jpeg", ".png"}
            or (not extension and mime_type in {"image/jpeg", "image/png"})
        ):
            await bot.send_photo(
                chat_id=endpoint.endpoint_id,
                photo=upload,
                caption=send_caption,
                request_timeout=120,
            )
        elif media_type == "video" and extension == ".mp4":
            await bot.send_video(
                chat_id=endpoint.endpoint_id,
                video=upload,
                caption=send_caption,
                request_timeout=120,
            )
        elif media_type == "audio" and extension in {".mp3", ".m4a"}:
            await bot.send_audio(
                chat_id=endpoint.endpoint_id,
                audio=upload,
                caption=send_caption,
                request_timeout=120,
            )
        elif media_type == "audio" and extension == ".ogg":
            await bot.send_voice(
                chat_id=endpoint.endpoint_id,
                voice=upload,
                caption=send_caption,
                request_timeout=120,
            )
        else:
            await bot.send_document(
                chat_id=endpoint.endpoint_id,
                document=upload,
                caption=send_caption,
                request_timeout=120,
            )
        if send_caption is None and caption:
            await self._send_to_telegram(endpoint, caption)

    def attach_bot(self, bot: Bot) -> None:
        self.telegram_bot = bot

    def _telegram_is_admin(self, message: Message) -> bool:
        return bool(message.from_user and message.from_user.id in self.telegram_admin_ids)

    async def _admin_denied(self, message: Message) -> None:
        await message.reply("Команда доступна только администраторам.")

    @staticmethod
    def _telegram_endpoint(message: Message) -> Endpoint:
        return Endpoint("telegram", message.chat.id)

    @staticmethod
    def _telegram_attachment_label(message: Any) -> str:
        for attribute, label in (
            ("photo", "фото"),
            ("video", "видео"),
            ("document", "файл"),
            ("voice", "голосовое сообщение"),
            ("audio", "аудио"),
            ("sticker", "стикер"),
            ("animation", "анимация"),
            ("video_note", "видеосообщение"),
            ("contact", "контакт"),
            ("location", "геопозиция"),
        ):
            if getattr(message, attribute, None):
                return f"[Вложение «{label}» не поддерживается для пересылки]"
        return ""

    @staticmethod
    def _find_media_url(value: Any) -> str | None:
        if isinstance(value, dict):
            direct = value.get("url")
            if isinstance(direct, str):
                return direct
            for child in value.values():
                found = Relay._find_media_url(child)
                if found:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = Relay._find_media_url(child)
                if found:
                    return found
        return None

    @staticmethod
    def _max_filename(
        payload: dict[str, Any], media_type: str, index: int, attachment_filename: Any = None
    ) -> str:
        fallback = {"image": "image.jpg", "video": "video.mp4", "audio": "audio.mp3", "file": f"file-{index + 1}.bin"}
        name = payload.get("name") or payload.get("filename") or attachment_filename or fallback[media_type]
        filename = os.path.basename(str(name).replace("\\", "/"))[:200]
        return filename or fallback[media_type]
