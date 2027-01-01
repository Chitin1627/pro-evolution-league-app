"""Lightweight async httpx Telegram Bot API client (sendMessage + sendPhoto) with retries & token redaction."""

import asyncio
import logging
from typing import Any, Callable, Dict, Optional, Tuple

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

    async def send_message(self, text: str) -> int:
        """Send a plain-text message to Telegram with 429 retry_after & transient retry handling."""
        safe_text = text[:TELEGRAM_MAX_MESSAGE_LEN] if len(text) > TELEGRAM_MAX_MESSAGE_LEN else text
        payload = {
            "chat_id": self._chat_id,
            "text": safe_text,
            "disable_web_page_preview": True,
        }
        return await self._post_with_retries(
            "sendMessage",
            lambda client, url: client.post(url, json=payload),
        )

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
