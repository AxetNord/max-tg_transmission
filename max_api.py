import asyncio
import ipaddress
from urllib.parse import quote, urljoin, urlsplit

import httpx


MAX_API_BASE = "https://platform-api2.max.ru"
MAX_UPLOAD_LIMIT = 20 * 1024 * 1024


class MaxAPI:
    def __init__(self, token: str) -> None:
        self.client = httpx.AsyncClient(
            base_url=MAX_API_BASE,
            headers={"Authorization": token},
            timeout=90,
        )
        self.media_client = httpx.AsyncClient(
            timeout=90,
        )

    async def close(self) -> None:
        await self.client.aclose()
        await self.media_client.aclose()

    async def subscribe(self, url: str, secret: str) -> None:
        response = await self.client.post(
            "/subscriptions",
            json={
                "url": url,
                "update_types": ["message_created", "bot_started", "bot_added", "bot_removed"],
                "secret": secret,
            },
        )
        response.raise_for_status()
        result = response.json()
        if result.get("success") is False:
            raise RuntimeError(f"MAX webhook subscription failed: {result.get('code', 'unknown error')}")

    async def send_text(self, endpoint_id: int, kind: str, text: str) -> None:
        await self.send_message(endpoint_id, kind, text)

    async def send_message(
        self,
        endpoint_id: int,
        kind: str,
        text: str,
        attachments: list[dict[str, object]] | None = None,
    ) -> None:
        parameter = "user_id" if kind == "user" else "chat_id"
        body: dict[str, object] = {"text": text}
        if attachments:
            body["attachments"] = attachments
        for attempt, delay in enumerate((0, 1, 2, 4)):
            if delay:
                await asyncio.sleep(delay)
            response = await self.client.post(
                "/messages",
                params={parameter: endpoint_id},
                json=body,
            )
            if response.is_error:
                try:
                    error = response.json()
                except ValueError:
                    error = {}
                if error.get("code") == "attachment.not.ready" and attempt < 3:
                    continue
            response.raise_for_status()
            return

    async def upload_media(
        self,
        media_type: str,
        filename: str,
        content: bytes,
        content_type: str,
    ) -> str:
        response = await self.client.post("/uploads", params={"type": media_type})
        response.raise_for_status()
        result = response.json()
        upload_url = result.get("url")
        token = self._find_media_token(result)
        if not isinstance(upload_url, str) or not upload_url:
            raise RuntimeError("MAX upload API returned no upload URL")
        self._validate_media_url(upload_url)
        current_url = upload_url
        upload_response: httpx.Response | None = None
        for redirect_count in range(6):
            uploaded = await self.media_client.post(
                current_url,
                files={"data": (filename, content, content_type)},
                follow_redirects=False,
            )
            if not uploaded.is_redirect:
                uploaded.raise_for_status()
                upload_response = uploaded
                break
            location = uploaded.headers.get("location")
            if not location or redirect_count == 5:
                raise RuntimeError("MAX media upload returned an invalid redirect")
            current_url = urljoin(current_url, location)
            self._validate_media_url(current_url)
        if token is None:
            if upload_response is None:
                raise RuntimeError("MAX media upload did not return a response")
            try:
                token = self._find_media_token(upload_response.json())
            except ValueError as exc:
                raise RuntimeError("MAX media upload returned no JSON media token") from exc
            if token is None:
                raise RuntimeError("MAX media upload response contained no media token")
        return token

    @staticmethod
    def _find_media_token(value: object) -> str | None:
        if isinstance(value, dict):
            token = value.get("token")
            if isinstance(token, str) and token:
                return token
            for child in value.values():
                found = MaxAPI._find_media_token(child)
                if found:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = MaxAPI._find_media_token(child)
                if found:
                    return found
        return None

    async def get_message(self, message_id: str) -> dict[str, object]:
        response = await self.client.get(f"/messages/{quote(message_id, safe='')}")
        response.raise_for_status()
        result = response.json()
        message = result.get("message", result)
        if not isinstance(message, dict):
            raise RuntimeError("MAX message API returned an invalid message")
        return message

    async def get_messages(
        self,
        chat_id: int,
        count: int = 100,
        from_timestamp: int | None = None,
        to_timestamp: int | None = None,
    ) -> list[dict[str, object]]:
        params: dict[str, int] = {"chat_id": chat_id, "count": count}
        if from_timestamp is not None:
            params["from"] = from_timestamp
        if to_timestamp is not None:
            params["to"] = to_timestamp
        response = await self.client.get(
            "/messages", params=params
        )
        response.raise_for_status()
        result = response.json()
        messages = result.get("messages", []) if isinstance(result, dict) else result
        if not isinstance(messages, list):
            raise RuntimeError("MAX messages API returned an invalid message list")
        return [message for message in messages if isinstance(message, dict)]

    async def get_video_url(self, video_token: str) -> str | None:
        details = await self.get_video_details(video_token)
        return self.video_url_from_details(details)

    async def get_video_details(self, video_token: str) -> dict[str, object]:
        response = await self.client.get(f"/videos/{quote(video_token, safe='')}")
        response.raise_for_status()
        details = response.json()
        if not isinstance(details, dict):
            raise RuntimeError("MAX video API returned invalid details")
        return details

    @staticmethod
    def video_url_from_details(details: dict[str, object]) -> str | None:
        urls = details.get("urls")
        if not isinstance(urls, dict):
            return None
        for resolution in ("mp4_480", "mp4_360", "mp4_240", "mp4_720", "mp4_1080", "mp4_144"):
            url = urls.get(resolution)
            if isinstance(url, str) and url:
                return url
        return None

    async def download_media(
        self, url: str, max_bytes: int = MAX_UPLOAD_LIMIT
    ) -> tuple[bytes, str | None]:
        current_url = url
        for redirect_count in range(6):
            self._validate_media_url(current_url)
            async with self.media_client.stream(
                "GET", current_url, follow_redirects=False
            ) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location or redirect_count == 5:
                        raise RuntimeError("MAX media download returned an invalid redirect")
                    current_url = urljoin(current_url, location)
                    continue
                response.raise_for_status()
                content_length = response.headers.get("content-length")
                if content_length and int(content_length) > max_bytes:
                    raise ValueError("MAX attachment exceeds the 20 MiB relay limit")
                content_type = response.headers.get("content-type", "").split(";", maxsplit=1)[0].strip()
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    content.extend(chunk)
                    if len(content) > max_bytes:
                        raise ValueError("MAX attachment exceeds the 20 MiB relay limit")
                return bytes(content), content_type or None
        raise RuntimeError("MAX media download exceeded the redirect limit")

    @staticmethod
    def _validate_media_url(url: str) -> None:
        parsed = urlsplit(url)
        hostname = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not hostname or parsed.username or parsed.password:
            raise ValueError("MAX media URL is not a trusted HTTPS URL")
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            address = None
        if address is not None and (not address.is_global):
            raise ValueError("MAX media URL must not point to a private network")
        if not any(
            hostname == suffix or hostname.endswith(f".{suffix}")
            for suffix in ("oneme.ru", "okcdn.ru", "max.ru")
        ):
            raise ValueError("MAX media URL uses an untrusted host")
