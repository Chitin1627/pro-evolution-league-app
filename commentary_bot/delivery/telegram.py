"""Lightweight async httpx Telegram Bot API client (sendMessage + sendPhoto) with retries & token redaction."""

import asyncio
import logging
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import httpx

logger = logging.getLogger(__name__)

TELEGRAM_MAX_MESSAGE_LEN = 4096
TELEGRAM_MAX_CAPTION_LEN = 1024
TELEGRAM_MAX_RETRIES = 3


class TelegramSender:
    """Minimal outbound Telegram Bot API sender (zero polling, low memory, token-redacted errors)."""

    def __init__(self, bot_token: str, chat_id: int) -> None:
        self._bot_token = bot_token
        self._base_url = f"https://api.telegram.org/bot{bot_token}"
        self._chat_id = chat_id

    def _redact(self, msg: str) -> str:
        if self._bot_token and self._bot_token in msg:
            return msg.replace(self._bot_token, "<REDACTED_BOT_TOKEN>")
        return msg

    async def _post_with_retries(
        self,
        endpoint: str,
        request_factory: Callable[[httpx.AsyncClient], Any],
        timeout_sec: float = 15.0,
    ) -> int:
        last_err = "Unknown Telegram error"
        url = f"{self._base_url}/{endpoint}"
        for attempt in range(1, TELEGRAM_MAX_RETRIES + 1):
            try:
                async with httpx.AsyncClient(timeout=timeout_sec) as client:
                    resp = await request_factory(client, url)

                if resp.status_code == 429:
                    retry_after = 5.0
                    try:
                        body: Dict[str, Any] = resp.json()
                        retry_after = float(body.get("parameters", {}).get("retry_after", 5.0))
                    except Exception:
                        pass
                    wait_sec = min(60.0, max(1.0, retry_after))
                    logger.warning(
                        "Telegram rate limit (429) on %s attempt %d/%d; sleeping %.1fs...",
                        endpoint,
                        attempt,
                        TELEGRAM_MAX_RETRIES,
                        wait_sec,
                    )
                    if attempt < TELEGRAM_MAX_RETRIES:
                        await asyncio.sleep(wait_sec)
                        continue

                if resp.status_code >= 500 and attempt < TELEGRAM_MAX_RETRIES:
                    backoff = 2.0 * attempt
                    logger.warning(
                        "Telegram server error (%d) on %s attempt %d/%d; retrying in %.1fs...",
                        resp.status_code,
                        endpoint,
                        attempt,
                        TELEGRAM_MAX_RETRIES,
                        backoff,
                    )
                    await asyncio.sleep(backoff)
                    continue

                resp.raise_for_status()
                data = resp.json()
                if not data.get("ok"):
                    raise RuntimeError(f"Telegram API rejected request: {self._redact(str(data))}")
                return int(data["result"]["message_id"])

            except httpx.TransportError as exc:
                last_err = self._redact(f"{type(exc).__name__}: {exc}")
                if attempt < TELEGRAM_MAX_RETRIES:
                    backoff = 2.0 * attempt
                    logger.warning(
                        "Telegram network error on %s attempt %d/%d (%s); retrying in %.1fs...",
                        endpoint,
                        attempt,
                        TELEGRAM_MAX_RETRIES,
                        type(exc).__name__,
                        backoff,
                    )
                    await asyncio.sleep(backoff)
                    continue
            except httpx.HTTPStatusError as exc:
                body_preview = ""
                try:
                    body_preview = f" - {exc.response.text[:200]}"
                except Exception:
                    pass
                last_err = self._redact(f"HTTP {exc.response.status_code}{body_preview}")
                break
            except Exception as exc:
                last_err = self._redact(f"{type(exc).__name__}: {exc}")
                break

        raise RuntimeError(f"Telegram {endpoint} failed: {last_err}")

    async def _call_json(
        self,
        endpoint: str,
        payload: Optional[Dict[str, Any]] = None,
        timeout_sec: float = 15.0,
    ) -> Any:
        url = f"{self._base_url}/{endpoint}"
        try:
            async with httpx.AsyncClient(timeout=timeout_sec) as client:
                resp = await client.post(url, json=payload or {})
            resp.raise_for_status()
            data = resp.json()
            if not data.get("ok"):
                raise RuntimeError(f"Telegram API rejected {endpoint}: {self._redact(str(data))}")
            return data["result"]
        except httpx.HTTPError as exc:
            raise RuntimeError(
                f"Telegram {endpoint} failed: {self._redact(f'{type(exc).__name__}: {exc}')}"
            ) from None

    async def send_message(
        self,
        text: str,
        *,
        parse_mode: Optional[str] = None,
        reply_to_message_id: Optional[int] = None,
    ) -> int:
        """Send a text/HTML message to Telegram with 429 retry_after & transient retry handling."""
        safe_text = text[:TELEGRAM_MAX_MESSAGE_LEN] if len(text) > TELEGRAM_MAX_MESSAGE_LEN else text
        payload: Dict[str, Any] = {
            "chat_id": self._chat_id,
            "text": safe_text,
            "disable_web_page_preview": True,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_to_message_id is not None:
            payload["reply_to_message_id"] = int(reply_to_message_id)
        return await self._post_with_retries(
            "sendMessage",
            lambda client, url: client.post(url, json=payload),
        )

    async def get_webhook_info(self) -> Dict[str, Any]:
        """Inspect Telegram webhook configuration (non-empty url conflicts with getUpdates)."""
        result = await self._call_json("getWebhookInfo", {}, timeout_sec=15.0)
        return dict(result) if isinstance(result, dict) else {}

    async def get_updates(
        self,
        *,
        offset: int = 0,
        timeout: int = 30,
        allowed_updates: Sequence[str] = ("message",),
    ) -> List[Dict[str, Any]]:
        """Long-poll Telegram updates."""
        result = await self._call_json(
            "getUpdates",
            {
                "offset": int(offset),
                "timeout": int(timeout),
                "allowed_updates": list(allowed_updates),
            },
            timeout_sec=float(timeout) + 15.0,
        )
        return list(result) if isinstance(result, list) else []

    async def download_file_bytes(self, file_id: str) -> Tuple[bytes, str]:
        """Resolve `getFile` and download file bytes (returns `(content_bytes, remote_path)`)."""
        file_info = await self._call_json("getFile", {"file_id": file_id}, timeout_sec=20.0)
        remote_path = str(file_info["file_path"])
        download_url = f"https://api.telegram.org/file/bot{self._bot_token}/{remote_path}"
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.get(download_url)
            resp.raise_for_status()
            return resp.content, remote_path
        except httpx.HTTPError as exc:
            raise RuntimeError(
                f"Telegram file download failed: {self._redact(f'{type(exc).__name__}: {exc}')}"
            ) from None

    async def set_message_reaction(self, message_id: int, emoji: str = "🎙️") -> bool:
        """Best-effort emoji reaction on a received voice note."""
        try:
            await self._call_json(
                "setMessageReaction",
                {
                    "chat_id": self._chat_id,
                    "message_id": int(message_id),
                    "reaction": [{"type": "emoji", "emoji": emoji}],
                },
                timeout_sec=10.0,
            )
            return True
        except Exception as exc:
            logger.debug("setMessageReaction failed on msg %s: %s", message_id, self._redact(str(exc)))
            return False

    async def send_photo(
        self,
        photo_bytes: bytes,
        caption: Optional[str] = None,
        filename: str = "tweet.png",
    ) -> int:
        """Send a PNG/JPEG image to Telegram with optional caption and retry handling."""
        data: Dict[str, Any] = {"chat_id": str(self._chat_id)}
        if caption:
            data["caption"] = caption[:TELEGRAM_MAX_CAPTION_LEN]
        return await self._post_with_retries(
            "sendPhoto",
            lambda client, url: client.post(
                url,
                data=data,
                files={"photo": (filename, photo_bytes, "image/png")},
            ),
            timeout_sec=30.0,
        )

    async def send_audio(
        self,
        audio_bytes: bytes,
        caption: Optional[str] = None,
        filename: str = "commentary.wav",
        reply_to_message_id: Optional[int] = None,
    ) -> int:
        """Send synthesized commentary audio to Telegram with optional caption, reply link, and retry handling."""
        data: Dict[str, Any] = {"chat_id": str(self._chat_id)}
        if caption:
            data["caption"] = caption[:TELEGRAM_MAX_CAPTION_LEN]
        if reply_to_message_id is not None:
            data["reply_to_message_id"] = str(int(reply_to_message_id))
        lower = filename.lower()
        if lower.endswith(".mp3"):
            mime = "audio/mpeg"
        elif lower.endswith(".ogg"):
            mime = "audio/ogg"
        else:
            mime = "audio/wav"
        return await self._post_with_retries(
            "sendAudio",
            lambda client, url: client.post(
                url,
                data=data,
                files={"audio": (filename, audio_bytes, mime)},
            ),
            timeout_sec=45.0,
        )

    async def send_photo_with_audio_reply(
        self,
        photo_bytes: bytes,
        audio_bytes: bytes,
        *,
        photo_caption: Optional[str] = None,
        audio_caption: Optional[str] = None,
        photo_filename: str = "poster.png",
        audio_filename: str = "debate.mp3",
    ) -> Tuple[int, int]:
        """
        Send a poster image and immediately follow with its audio reply using pre-generated bytes
        so there is zero generation lag between the two Telegram messages.
        """
        photo_msg_id = await self.send_photo(
            photo_bytes,
            caption=photo_caption,
            filename=photo_filename,
        )
        audio_msg_id = await self.send_audio(
            audio_bytes,
            caption=audio_caption,
            filename=audio_filename,
            reply_to_message_id=photo_msg_id,
        )
        return photo_msg_id, audio_msg_id
