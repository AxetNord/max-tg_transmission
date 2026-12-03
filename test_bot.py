import logging
import re
import tempfile
import unittest
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.filters import Command
from aiogram.types import Chat, Message, MessageEntity, User
import httpx
from PIL import Image

from bot import Relay, TelegramMedia, split_text, telegram_media
from config import Settings
from main import TelegramTokenRedactionFilter, _redact_max_debug_payload
from max_api import MAX_API_BASE, MaxAPI
from store import Endpoint, PairStore


class TelegramTokenRedactionTests(unittest.TestCase):
    def test_max_debug_payload_redacts_tokens_and_urls(self) -> None:
        redacted = _redact_max_debug_payload({
            "message": {
                "body": {"text": "circle"},
                "token": "media-secret",
                "download_url": "https://cdn.example/signed",
            },
            "secret": "webhook-secret",
        })

        self.assertEqual(redacted["message"]["body"]["text"], "circle")
        self.assertEqual(redacted["message"]["token"], "[REDACTED]")
        self.assertEqual(redacted["message"]["download_url"], "[REDACTED]")
        self.assertEqual(redacted["secret"], "[REDACTED]")

    def test_redacts_token_from_http_request_log(self) -> None:
        token = "123456:secret_token"
        record = logging.LogRecord(
            "httpx",
            logging.INFO,
            __file__,
            1,
            'HTTP Request: POST https://api.telegram.org/bot%s/sendMessage "%s"',
            (token, "HTTP/1.1 200 OK"),
            None,
        )

        TelegramTokenRedactionFilter().filter(record)

        self.assertNotIn(token, record.getMessage())
        self.assertIn("bot[REDACTED]/sendMessage", record.getMessage())

    def test_redacts_token_from_exception_traceback(self) -> None:
        token = "123456:secret_token"
        try:
            raise RuntimeError(f"https://api.telegram.org/bot{token}/sendMessage")
        except RuntimeError as error:
            record = logging.LogRecord(
                "telegram",
                logging.ERROR,
                __file__,
                1,
                "Request failed",
                (),
                (type(error), error, error.__traceback__),
            )

        TelegramTokenRedactionFilter().filter(record)

        self.assertNotIn(token, record.exc_text or "")
        self.assertIn("bot[REDACTED]/sendMessage", record.exc_text or "")


class AiogramCommandFilterTests(unittest.IsolatedAsyncioTestCase):
    async def test_fallback_matches_messages_but_not_unknown_commands(self) -> None:
        bot = Bot(token="123456:example_token")
        command_filter = ~Command(re.compile(r".+"), ignore_mention=True)
        try:
            for text, entities, expected in (
                (
                    "/unknown",
                    [MessageEntity(type="bot_command", offset=0, length=8)],
                    False,
                ),
                (
                    "/unknown@another_bot",
                    [MessageEntity(type="bot_command", offset=0, length=20)],
                    False,
                ),
                ("ordinary text", None, True),
            ):
                message = Message(
                    message_id=1,
                    date=datetime.now(timezone.utc),
                    chat=Chat(id=123, type="private"),
                    from_user=User(id=1, is_bot=False, first_name="Tester"),
                    text=text,
                    entities=entities,
                ).as_(bot)
                result = await command_filter(message, bot)
                self.assertEqual(bool(result), expected)
        finally:
            await bot.session.close()


class MaxMediaAPITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.api = MaxAPI("test-token")
        await self.api.close()

    async def asyncTearDown(self) -> None:
        await self.api.close()

    async def test_upload_uses_max_token_only_for_upload_ticket_request(self) -> None:
        requests: list[httpx.Request] = []

        def responder(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path == "/uploads":
                return httpx.Response(
                    200,
                    json={"url": "https://iu.oneme.ru/upload"},
                    request=request,
                )
            return httpx.Response(
                200,
                json={"photos": {"photoIds": {"token": "media-token"}}},
                request=request,
            )

        transport = httpx.MockTransport(responder)
        self.api.client = httpx.AsyncClient(
            base_url=MAX_API_BASE,
            headers={"Authorization": "test-token"},
            transport=transport,
        )
        self.api.media_client = httpx.AsyncClient(transport=transport)

        token = await self.api.upload_media("image", "photo.jpg", b"image-data", "image/jpeg")

        self.assertEqual(token, "media-token")
        self.assertEqual(requests[0].headers["Authorization"], "test-token")
        self.assertNotIn("Authorization", requests[1].headers)
        self.assertIn(b'name="data"', requests[1].content)

    async def test_upload_uses_token_from_ticket_when_available(self) -> None:
        def responder(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/uploads":
                return httpx.Response(
                    200,
                    json={"url": "https://iu.oneme.ru/upload", "token": "ticket-token"},
                    request=request,
                )
            return httpx.Response(200, request=request)

        transport = httpx.MockTransport(responder)
        self.api.client = httpx.AsyncClient(
            base_url=MAX_API_BASE,
            headers={"Authorization": "test-token"},
            transport=transport,
        )
        self.api.media_client = httpx.AsyncClient(transport=transport)

        token = await self.api.upload_media("audio", "voice.ogg", b"audio-data", "audio/ogg")

        self.assertEqual(token, "ticket-token")

    async def test_get_messages_requests_recent_messages_for_chat(self) -> None:
        requests: list[httpx.Request] = []

        def responder(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json={"messages": [{"timestamp": 123, "body": {"mid": "video-1"}}]},
                request=request,
            )

        self.api.client = httpx.AsyncClient(
            base_url=MAX_API_BASE,
            headers={"Authorization": "test-token"},
            transport=httpx.MockTransport(responder),
        )

        messages = await self.api.get_messages(101, count=100)

        self.assertEqual(messages[0]["body"]["mid"], "video-1")
        self.assertEqual(requests[0].url.params["chat_id"], "101")
        self.assertEqual(requests[0].url.params["count"], "100")


class PairStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = PairStore(str(Path(self.temp_dir.name) / "test.sqlite3"))
        self.store.initialize()

    def tearDown(self) -> None:
        self.store.connection.close()
        self.temp_dir.cleanup()

    def test_one_time_token_connects_endpoints_in_both_directions(self) -> None:
        max_chat = Endpoint("max", 101, "chat")
        telegram_chat = Endpoint("telegram", -202)
        token = self.store.create_token(max_chat)

        self.assertEqual(self.store.connect(token, telegram_chat), max_chat)
        self.assertEqual(self.store.peer_for(max_chat), telegram_chat)
        self.assertEqual(self.store.peer_for(telegram_chat), max_chat)
        self.assertIsNone(self.store.connect(token, Endpoint("telegram", -303)))

    def test_token_cannot_connect_two_chats_on_same_platform(self) -> None:
        token = self.store.create_token(Endpoint("telegram", -101))

        self.assertIsNone(self.store.connect(token, Endpoint("telegram", -202)))
        self.assertIsNone(self.store.peer_for(Endpoint("telegram", -101)))

    def test_disconnect_removes_pairing(self) -> None:
        max_chat = Endpoint("max", 101, "chat")
        telegram_chat = Endpoint("telegram", -202)
        token = self.store.create_token(max_chat)
        self.store.connect(token, telegram_chat)

        self.assertTrue(self.store.disconnect(telegram_chat))
        self.assertIsNone(self.store.peer_for(max_chat))
        self.assertFalse(self.store.disconnect(telegram_chat))

    def test_queue_payload_survives_reopen_and_delete_marks_source_handled(self) -> None:
        item_id = self.store.enqueue_delivery(
            "telegram",
            "-202:77",
            Endpoint("max", 101),
            {"text": "message", "media": [{"content": "cGhvdG8="}]},
        )
        self.store.record_queue_failure(item_id, "MAX returned 400", 60)
        self.store.connection.close()
        self.store = PairStore(str(Path(self.temp_dir.name) / "test.sqlite3"))
        self.store.initialize()

        item = self.store.queue_item(item_id)
        self.assertIsNotNone(item)
        self.assertEqual(item["payload"]["media"][0]["content"], "cGhvdG8=")
        self.assertEqual(item["attempts"], 1)
        self.assertEqual(item["last_error"], "MAX returned 400")
        self.assertEqual(self.store.enqueue_delivery(
            "telegram",
            "-202:77",
            Endpoint("max", 101),
            {"text": "duplicate", "media": []},
        ), item_id)

        self.assertTrue(self.store.delete_queue_item(item_id))
        self.assertTrue(self.store.was_delivered("telegram", "-202:77"))


class SplitTextTests(unittest.TestCase):
    def test_split_respects_limit_and_preserves_every_character(self) -> None:
        text = ("строка с пробелами\n" * 300) + ("x" * 5000)
        chunks = split_text(text, limit=120)

        self.assertTrue(all(len(chunk) <= 120 for chunk in chunks))
        self.assertEqual("".join(chunks), text)


class MaxForwardedMessageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = PairStore(str(Path(self.temp_dir.name) / "queue.sqlite3"))
        self.store.initialize()
        token = self.store.create_token(Endpoint("max", 101))
        self.store.connect(token, Endpoint("telegram", -202))

    def tearDown(self) -> None:
        self.store.connection.close()
        self.temp_dir.cleanup()

    async def test_forwarded_message_text_is_sent_to_telegram(self) -> None:
        telegram_endpoint = Endpoint("telegram", -202)
        relay = Relay(self.store, SimpleNamespace(), frozenset(), frozenset())
        relay._send_to_telegram = AsyncMock()

        await relay.handle_max_update({
            "update_type": "message_created",
            "message": {
                "sender": {"user_id": 101, "first_name": "Alex"},
                "recipient": {"chat_type": "group", "chat_id": 101},
                "body": {"text": "Комментарий к пересылке"},
                "link": {
                    "type": "forward",
                    "message": {
                        "mid": "source-1",
                        "text": "Текст оригинала",
                    },
                },
            },
        })

        relay._send_to_telegram.assert_awaited_once_with(
            telegram_endpoint,
            "[MAX: Alex]\nКомментарий к пересылке\nТекст оригинала",
        )

    async def test_forwarded_photo_is_downloaded_from_original_message(self) -> None:
        telegram_endpoint = Endpoint("telegram", -202)
        image = {
            "type": "image",
            "payload": {"url": "https://cdn.oneme.ru/photo.jpg"},
        }
        max_api = SimpleNamespace(
            get_message=AsyncMock(return_value={"body": {"attachments": [image]}}),
            download_media=AsyncMock(return_value=(b"photo-data", "image/jpeg")),
        )
        relay = Relay(self.store, max_api, frozenset(), frozenset())
        relay._send_max_file_to_telegram = AsyncMock()

        await relay.handle_max_update({
            "update_type": "message_created",
            "message": {
                "sender": {"user_id": 101, "first_name": "Alex"},
                "recipient": {"chat_type": "group", "chat_id": 101},
                "body": {"text": "Комментарий к фото"},
                "link": {
                    "type": "forward",
                    "message": {
                        "mid": "source-photo",
                        "text": "Текст у фотографии",
                        "attachments": [image],
                    },
                },
            },
        })

        max_api.get_message.assert_not_awaited()
        relay._send_max_file_to_telegram.assert_awaited_once_with(
            telegram_endpoint,
            "image",
            "image.jpg",
            "image/jpeg",
            b"photo-data",
            "[MAX: Alex]\nКомментарий к фото\nТекст у фотографии",
            False,
        )

    async def test_webp_image_is_sent_as_telegram_photo(self) -> None:
        telegram_endpoint = Endpoint("telegram", -202)
        bot = SimpleNamespace(
            send_photo=AsyncMock(),
            send_document=AsyncMock(),
        )
        relay = Relay(SimpleNamespace(), SimpleNamespace(), frozenset(), frozenset())
        relay.attach_bot(bot)
        webp = BytesIO()
        Image.new("RGB", (2, 2), (20, 120, 220)).save(webp, format="WEBP")

        await relay._send_max_file_to_telegram(
            telegram_endpoint,
            "image",
            "photo.webp",
            "image/webp",
            webp.getvalue(),
            "[MAX: Alex]\nПодпись фото",
        )

        bot.send_photo.assert_awaited_once()
        self.assertEqual(
            bot.send_photo.await_args.kwargs["caption"],
            "[MAX: Alex]\nПодпись фото",
        )
        self.assertEqual(
            bot.send_photo.await_args.kwargs["photo"].filename,
            "photo.jpg",
        )
        bot.send_document.assert_not_awaited()

    async def test_video_note_uses_telegram_send_video_note(self) -> None:
        telegram_endpoint = Endpoint("telegram", -202)
        bot = SimpleNamespace(
            send_video_note=AsyncMock(),
            send_video=AsyncMock(),
        )
        relay = Relay(SimpleNamespace(), SimpleNamespace(), frozenset(), frozenset())
        relay.attach_bot(bot)
        relay._send_to_telegram = AsyncMock()

        await relay._send_max_file_to_telegram(
            telegram_endpoint,
            "video",
            "circle.mp4",
            "video/mp4",
            b"video-data",
            "[MAX: Alex]\nТекст кружка",
            True,
        )

        bot.send_video_note.assert_awaited_once()
        bot.send_video.assert_not_awaited()
        relay._send_to_telegram.assert_awaited_once_with(
            telegram_endpoint,
            "[MAX: Alex]\nТекст кружка",
        )

    def test_square_video_without_round_marker_is_not_a_video_note(self) -> None:
        self.assertFalse(
            Relay._is_video_note(
                {},
                {"thumbnail": {"width": 240, "height": 240, "duration": 30}},
            )
        )

    async def test_unavailable_forwarded_photo_does_not_fail_webhook(self) -> None:
        telegram_endpoint = Endpoint("telegram", -202)
        request = httpx.Request(
            "GET", "https://platform-api2.max.ru/messages/source-photo"
        )
        response = httpx.Response(404, request=request)
        max_api = SimpleNamespace(
            get_message=AsyncMock(
                side_effect=httpx.HTTPStatusError(
                    "Not Found", request=request, response=response
                )
            )
        )
        relay = Relay(self.store, max_api, frozenset(), frozenset())
        relay._send_to_telegram = AsyncMock()

        await relay.handle_max_update({
            "update_type": "message_created",
            "message": {
                "sender": {"user_id": 101, "first_name": "Alex"},
                "recipient": {"chat_type": "group", "chat_id": 101},
                "body": None,
                "link": {
                    "type": "forward",
                    "message": {
                        "mid": "source-photo",
                        "attachments": [{
                            "type": "image",
                            "payload": {"photo_id": 123},
                        }],
                    },
                },
            },
        })

        relay._send_to_telegram.assert_awaited_once_with(
            telegram_endpoint,
            "[MAX: Alex]\n[Не удалось переслать вложения MAX: image]",
        )

    async def test_empty_webhook_recovers_unique_video_by_timestamp(self) -> None:
        timestamp = 1_700_000_000_000
        recovered_message = {
            "timestamp": timestamp,
            "sender": {"user_id": 303, "first_name": "MAX user"},
            "recipient": {"chat_id": 101, "chat_type": "chat"},
            "body": {
                "mid": "circle-1",
                "attachments": [{
                    "type": "video",
                    "payload": {"token": "video-token"},
                }],
            },
        }
        max_api = SimpleNamespace(
            get_messages=AsyncMock(return_value=[recovered_message]),
            get_video_details=AsyncMock(return_value={
                "urls": {"mp4_480": "https://cdn.oneme.ru/circle.mp4"},
                "thumbnail": {"width": 240, "height": 240, "duration": 30},
            }),
            video_url_from_details=MaxAPI.video_url_from_details,
            download_media=AsyncMock(return_value=(b"video-data", "video/mp4")),
        )
        relay = Relay(self.store, max_api, frozenset(), frozenset())
        relay._send_max_file_to_telegram = AsyncMock()

        await relay.handle_max_update({
            "update_type": "message_created",
            "timestamp": timestamp,
        })

        max_api.get_messages.assert_awaited_once_with(101, count=100)
        relay._send_max_file_to_telegram.assert_awaited_once_with(
            Endpoint("telegram", -202),
            "video",
            "video.mp4",
            "video/mp4",
            b"video-data",
            "[MAX: MAX user]",
            False,
        )

    async def test_empty_webhook_uses_timestamp_range_when_recent_list_misses_video(self) -> None:
        timestamp = 1_700_000_000_000
        recovered_message = {
            "timestamp": timestamp,
            "sender": {"user_id": 303, "first_name": "MAX user"},
            "recipient": {"chat_id": 101, "chat_type": "chat"},
            "body": {
                "mid": "circle-range-1",
                "attachments": [{
                    "type": "video",
                    "payload": {"token": "video-token"},
                }],
            },
        }

        async def list_messages(
            chat_id: int,
            count: int,
            from_timestamp: int | None = None,
            to_timestamp: int | None = None,
        ) -> list[dict[str, Any]]:
            if from_timestamp is None:
                return []
            self.assertEqual(chat_id, 101)
            self.assertEqual(from_timestamp, timestamp - 5000)
            self.assertEqual(to_timestamp, timestamp + 5000)
            return [recovered_message]

        max_api = SimpleNamespace(
            get_messages=AsyncMock(side_effect=list_messages),
            get_video_details=AsyncMock(return_value={
                "urls": {"mp4_480": "https://cdn.oneme.ru/circle.mp4"},
                "thumbnail": {"width": 240, "height": 240, "duration": 30},
            }),
            video_url_from_details=MaxAPI.video_url_from_details,
            download_media=AsyncMock(return_value=(b"video-data", "video/mp4")),
        )
        relay = Relay(self.store, max_api, frozenset(), frozenset())
        relay._send_max_file_to_telegram = AsyncMock()

        await relay.handle_max_update({
            "update_type": "message_created",
            "timestamp": timestamp,
        })

        self.assertEqual(max_api.get_messages.await_count, 2)
        relay._send_max_file_to_telegram.assert_awaited_once()

    async def test_failed_delivery_stays_queued_and_can_be_retried(self) -> None:
        relay = Relay(self.store, SimpleNamespace(), frozenset(), frozenset())
        relay._send_to_telegram = AsyncMock(side_effect=[RuntimeError("temporary error"), None])

        await relay.handle_max_update({
            "update_type": "message_created",
            "message": {
                "sender": {"user_id": 101, "first_name": "Alex"},
                "recipient": {"chat_type": "group", "chat_id": 101},
                "body": {"mid": "retry-message", "text": "keep me"},
            },
        })

        queued = self.store.queued_deliveries()
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["attempts"], 1)
        self.assertIn("temporary error", queued[0]["last_error"])
        item_id = queued[0]["id"]
        self.store.connection.execute(
            "UPDATE message_queue SET next_attempt_at = 0 WHERE id = ?", (item_id,)
        )
        self.store.connection.commit()

        self.assertTrue(await relay._process_queue_item(item_id))
        self.assertEqual(self.store.queued_deliveries(), [])
        self.assertTrue(self.store.was_delivered("max", "retry-message"))

    async def test_max_queue_commands_are_admin_only_and_delete_items(self) -> None:
        item_id = self.store.enqueue_delivery(
            "telegram",
            "-202:78",
            Endpoint("max", 101),
            {"text": "stuck message", "media": [], "after_text": []},
        )
        relay = Relay(self.store, SimpleNamespace(), frozenset(), frozenset({101}))
        relay._send_to_max = AsyncMock()

        await relay._handle_max_command(
            Endpoint("max", 101), {"user_id": 101}, "/queue", ""
        )
        self.assertIn(f"#{item_id}", relay._send_to_max.await_args.args[1])
        await relay._handle_max_command(
            Endpoint("max", 101), {"user_id": 101}, "/queue_delete", str(item_id)
        )
        self.assertIsNone(self.store.queue_item(item_id))

        await relay._handle_max_command(
            Endpoint("max", 101), {"user_id": 999}, "/queue", ""
        )
        self.assertEqual(
            relay._send_to_max.await_args.args[1],
            "Команда доступна только администраторам.",
        )

    async def test_telegram_to_max_failure_is_saved_in_queue(self) -> None:
        request = httpx.Request("POST", "https://platform-api2.max.ru/messages")
        response = httpx.Response(400, request=request, text='{"code":"bad_request"}')
        max_api = SimpleNamespace(
            send_text=AsyncMock(
                side_effect=httpx.HTTPStatusError(
                    "Bad Request", request=request, response=response
                )
            )
        )
        relay = Relay(self.store, max_api, frozenset(), frozenset())
        message = SimpleNamespace(
            chat=SimpleNamespace(id=-202),
            message_id=88,
            from_user=SimpleNamespace(full_name="Tester"),
            text="Do not lose me",
            caption=None,
            photo=(),
            animation=None,
            video=None,
            audio=None,
            voice=None,
            video_note=None,
            document=None,
            sticker=None,
        )

        await relay.telegram_message(message, SimpleNamespace())

        queued = self.store.queued_deliveries()
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["source_platform"], "telegram")
        self.assertEqual(queued[0]["destination_platform"], "max")
        self.assertIn("bad_request", queued[0]["last_error"])

    async def test_telegram_admin_can_list_and_delete_queue(self) -> None:
        item_id = self.store.enqueue_delivery(
            "max",
            "stuck-max-message",
            Endpoint("telegram", -202),
            {"text": "stuck message", "media": [], "after_text": []},
        )
        relay = Relay(self.store, SimpleNamespace(), frozenset({7}), frozenset())
        list_message = SimpleNamespace(
            from_user=SimpleNamespace(id=7),
            reply=AsyncMock(),
        )

        await relay.telegram_queue(list_message)
        self.assertIn(f"#{item_id}", list_message.reply.await_args.args[0])

        delete_message = SimpleNamespace(
            from_user=SimpleNamespace(id=7),
            text=f"/queue_delete {item_id}",
            reply=AsyncMock(),
        )
        await relay.telegram_queue_delete(delete_message)
        self.assertIsNone(self.store.queue_item(item_id))
        self.assertEqual(delete_message.reply.await_args.args[0], "Элемент очереди удалён.")


class MediaAndConfigTests(unittest.TestCase):
    def test_telegram_document_name_is_sanitized_and_mapped_to_max_file(self) -> None:
        message = SimpleNamespace(
            photo=(),
            video=None,
            animation=None,
            audio=None,
            voice=None,
            video_note=None,
            document=SimpleNamespace(
                file_id="tg-file-id",
                file_name="../../report.pdf",
                mime_type="application/pdf",
            ),
            sticker=None,
        )

        self.assertEqual(
            telegram_media(message),
            TelegramMedia(
                file_id="tg-file-id",
                filename="report.pdf",
                max_type="file",
                mime_type="application/pdf",
            ),
        )

    def test_proxy_is_optional_and_accepts_socks5_url(self) -> None:
        environment = {
            "TELEGRAM_BOT_TOKEN": "telegram",
            "MAX_BOT_TOKEN": "max",
            "MAX_WEBHOOK_URL": "https://relay.example/max/webhook",
            "MAX_WEBHOOK_SECRET": "valid_secret",
            "TELEGRAM_ADMIN_IDS": "1",
            "MAX_ADMIN_IDS": "2",
            "TELEGRAM_PROXY_URL": "socks5://proxy.example:1080",
        }
        with patch.dict("os.environ", environment, clear=True):
            settings = Settings.from_env()

        self.assertEqual(settings.telegram_proxy_url, "socks5://proxy.example:1080")

    def test_https_telegram_proxy_is_rejected(self) -> None:
        environment = {
            "TELEGRAM_BOT_TOKEN": "telegram",
            "MAX_BOT_TOKEN": "max",
            "MAX_WEBHOOK_URL": "https://relay.example/max/webhook",
            "MAX_WEBHOOK_SECRET": "valid_secret",
            "TELEGRAM_ADMIN_IDS": "1",
            "MAX_ADMIN_IDS": "2",
            "TELEGRAM_PROXY_URL": "https://proxy.example:3128",
        }
        with patch.dict("os.environ", environment, clear=True):
            with self.assertRaisesRegex(ValueError, "http:// or socks5://"):
                Settings.from_env()

    def test_max_media_url_accepts_official_storage_and_rejects_private_hosts(self) -> None:
        MaxAPI._validate_media_url("https://iu.oneme.ru/uploadImage?sig=example")
        with self.assertRaises(ValueError):
            MaxAPI._validate_media_url("https://127.0.0.1/internal")

    def test_video_details_selects_a_direct_mp4_url(self) -> None:
        self.assertEqual(
            MaxAPI.video_url_from_details({
                "urls": {
                    "mp4_1080": "https://cdn.oneme.ru/1080.mp4",
                    "mp4_480": "https://cdn.oneme.ru/480.mp4",
                }
            }),
            "https://cdn.oneme.ru/480.mp4",
        )


if __name__ == "__main__":
    unittest.main()
