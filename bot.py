import asyncio
import mimetypes
import os
import re
from dataclasses import dataclass
from io import BytesIO
from typing import Any

from telegram import InputFile, Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from max_api import MaxAPI
from store import Endpoint, PairStore


MAX_TEXT_LIMIT = 3900
MAX_FILE_SIZE = 20 * 1024 * 1024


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

    def install_telegram_handlers(self, application: Application) -> None:
        application.add_handler(CommandHandler("start", self.telegram_help))
        application.add_handler(CommandHandler("help", self.telegram_help))
        application.add_handler(CommandHandler("id", self.telegram_id))
        application.add_handler(CommandHandler("pair", self.telegram_pair))
        application.add_handler(CommandHandler("connect", self.telegram_connect))
        application.add_handler(CommandHandler("status", self.telegram_status))
        application.add_handler(CommandHandler("disconnect", self.telegram_disconnect))
        application.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, self.telegram_message))

    async def telegram_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_message:
            await update.effective_message.reply_text(
                "Пересылка MAX ↔ Telegram.\n"
                "/pair — создать одноразовый токен в этом чате\n"
                "/connect <токен> — связать этот чат с токеном из другого мессенджера\n"
                "/status — проверить связь\n"
                "/disconnect — отключить связь\n"
                "/id — показать ваш ID для настройки администраторов"
            )

    async def telegram_id(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_message and update.effective_user:
            await update.effective_message.reply_text(f"Ваш Telegram ID: {update.effective_user.id}")

    async def telegram_pair(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._telegram_is_admin(update):
            await self._admin_denied(update)
            return
        endpoint = self._telegram_endpoint(update)
        if endpoint is None or update.effective_message is None:
            return
        token = self.store.create_token(endpoint)
        await update.effective_message.reply_text(
            f"Токен: {token}\nОтправьте в MAX: /connect {token}\n"
            "Токен действует 15 минут и используется один раз."
        )

    async def telegram_connect(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._telegram_is_admin(update):
            await self._admin_denied(update)
            return
        endpoint = self._telegram_endpoint(update)
        message = update.effective_message
        if endpoint is None or message is None:
            return
        token = context.args[0] if context.args else ""
        if not re.fullmatch(r"[A-Fa-f0-9]{8}", token):
            await message.reply_text("Использование: /connect <8-значный токен>")
            return
        if self.store.connect(token, endpoint) is None:
            await message.reply_text("Токен недействителен, истёк или создан в Telegram. Создайте новый токен в MAX.")
            return
        await message.reply_text("Чаты связаны. Сообщения будут пересылаться в обе стороны.")

    async def telegram_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._telegram_is_admin(update):
            await self._admin_denied(update)
            return
        endpoint = self._telegram_endpoint(update)
        message = update.effective_message
        if endpoint is not None and message is not None:
            await message.reply_text(
                "Чат связан с MAX." if self.store.peer_for(endpoint) else "Этот чат пока не связан."
            )

    async def telegram_disconnect(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._telegram_is_admin(update):
            await self._admin_denied(update)
            return
        endpoint = self._telegram_endpoint(update)
        message = update.effective_message
        if endpoint is not None and message is not None:
            removed = self.store.disconnect(endpoint)
            await message.reply_text("Связь отключена." if removed else "У этого чата нет связи.")

    async def telegram_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        endpoint = self._telegram_endpoint(update)
        if message is None or endpoint is None:
            return
        peer = self.store.peer_for(endpoint)
        if peer is None:
            return
        sender = update.effective_user.full_name if update.effective_user else "Пользователь Telegram"
        content = message.text or message.caption or ""
        relay_text = f"[Telegram: {sender}]\n{content}".rstrip()
        media = telegram_media(message)
        if media:
            telegram_file = await context.bot.get_file(media.file_id)
            if telegram_file.file_size and telegram_file.file_size > MAX_FILE_SIZE:
                await message.reply_text("Файл больше лимита пересылки (20 MiB) и не был отправлен.")
                return
            data = bytes(await telegram_file.download_as_bytearray())
            if len(data) > MAX_FILE_SIZE:
                await message.reply_text("Файл больше лимита пересылки (20 MiB) и не был отправлен.")
                return
            await self._send_to_max(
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
        await self._send_to_max(peer, relay_text)

    async def handle_max_update(self, payload: dict[str, Any]) -> None:
        if payload.get("update_type") != "message_created":
            return
        message = payload.get("message")
        if not isinstance(message, dict):
            return
        sender = message.get("sender") or {}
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
        if message_id and self.store.was_delivered("max", message_id):
            return
        text = body.get("text") or ""
        command = text.strip().split(maxsplit=1)
        command_name = command[0].split("@", maxsplit=1)[0].lower() if command else ""
        if command_name == "/id":
            await self._send_to_max(endpoint, f"Ваш MAX ID: {sender.get('user_id', 'неизвестен')}")
            if message_id:
                self.store.mark_delivered("max", message_id)
            return
        if command_name in {"/help", "/start", "/pair", "/connect", "/status", "/disconnect"}:
            await self._handle_max_command(endpoint, sender, command_name, command[1] if len(command) > 1 else "")
            if message_id:
                self.store.mark_delivered("max", message_id)
            return
        peer = self.store.peer_for(endpoint)
        if peer is None:
            return
        sender_name = " ".join(
            part for part in (sender.get("first_name"), sender.get("last_name")) if part
        ) or "Пользователь MAX"
        relay_text = f"[MAX: {sender_name}]\n{body.get('text') or ''}".rstrip()
        attachments = body.get("attachments") or []
        media_attachments = [
            item for item in attachments
            if isinstance(item, dict) and item.get("type") in {"image", "video", "audio", "file"}
        ]
        if media_attachments and message_id:
            refreshed = await self.max_api.get_message(message_id)
            refreshed_body = refreshed.get("body") or refreshed
            refreshed_attachments = refreshed_body.get("attachments") or []
            if len(refreshed_attachments) == len(attachments):
                attachments = refreshed_attachments

        transferred = 0
        sent_media = 0
        skipped: list[str] = []
        for index, item in enumerate(attachments):
            if not isinstance(item, dict):
                continue
            media_type = item.get("type")
            if media_type not in {"image", "video", "audio", "file"}:
                skipped.append(str(media_type or "неизвестное"))
                continue
            raw_payload = item.get("payload")
            payload = raw_payload if isinstance(raw_payload, dict) else {}
            if media_type == "video" and isinstance(payload.get("token"), str):
                url = await self.max_api.get_video_url(payload["token"])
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
            await self._send_max_file_to_telegram(
                peer,
                media_type,
                filename,
                mime_type,
                content,
                relay_text if sent_media == 0 else "",
            )
            sent_media += 1

        if skipped:
            suffix = ", ".join(skipped)
            notice = f"[Не удалось переслать вложения MAX: {suffix}]"
            if sent_media:
                await self._send_to_telegram(peer, notice)
            else:
                relay_text = f"{relay_text}\n{notice}".strip()
        if not media_attachments or (skipped and transferred == 0) or not attachments:
            if relay_text:
                await self._send_to_telegram(peer, relay_text)
        if message_id:
            self.store.mark_delivered("max", message_id)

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
        application = self.telegram_application
        for chunk in split_text(text):
            await application.bot.send_message(chat_id=endpoint.endpoint_id, text=chunk)

    async def _send_max_file_to_telegram(
        self,
        endpoint: Endpoint,
        media_type: str,
        filename: str,
        mime_type: str,
        content: bytes,
        caption: str,
    ) -> None:
        bot = self.telegram_application.bot
        upload = InputFile(BytesIO(content), filename=filename)
        caption_length = len(caption.encode("utf-16-le")) // 2
        send_caption = caption if caption_length <= 1024 else None
        extension = os.path.splitext(filename)[1].lower()
        if media_type == "image" and extension == ".gif":
            await bot.send_animation(chat_id=endpoint.endpoint_id, animation=upload, caption=send_caption)
        elif media_type == "image" and (
            extension in {".jpg", ".jpeg", ".png"}
            or (not extension and mime_type in {"image/jpeg", "image/png"})
        ):
            await bot.send_photo(chat_id=endpoint.endpoint_id, photo=upload, caption=send_caption)
        elif media_type == "video" and extension == ".mp4":
            await bot.send_video(chat_id=endpoint.endpoint_id, video=upload, caption=send_caption)
        elif media_type == "audio" and extension in {".mp3", ".m4a"}:
            await bot.send_audio(chat_id=endpoint.endpoint_id, audio=upload, caption=send_caption)
        elif media_type == "audio" and extension == ".ogg":
            await bot.send_voice(chat_id=endpoint.endpoint_id, voice=upload, caption=send_caption)
        else:
            await bot.send_document(chat_id=endpoint.endpoint_id, document=upload, caption=send_caption)
        if send_caption is None and caption:
            await self._send_to_telegram(endpoint, caption)

    def attach_application(self, application: Application) -> None:
        self.telegram_application = application

    def _telegram_is_admin(self, update: Update) -> bool:
        return bool(update.effective_user and update.effective_user.id in self.telegram_admin_ids)

    async def _admin_denied(self, update: Update) -> None:
        if update.effective_message:
            await update.effective_message.reply_text("Команда доступна только администраторам.")

    @staticmethod
    def _telegram_endpoint(update: Update) -> Endpoint | None:
        chat = update.effective_chat
        return Endpoint("telegram", chat.id) if chat else None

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
