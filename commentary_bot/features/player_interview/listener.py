"""24/7 Telegram getUpdates listener detecting voice-note replies to player interview questions."""

import asyncio
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Dict, Optional, Tuple

from commentary_bot.config import Settings
from commentary_bot.db.state_store import StateStore
from commentary_bot.delivery.telegram import TelegramSender
from commentary_bot.features.player_interview.transcriber import InterviewTranscriber

logger = logging.getLogger(__name__)


def _extract_audio_meta(msg: Dict[str, Any]) -> Optional[Tuple[str, str, int]]:
    voice = msg.get("voice")
    if isinstance(voice, dict) and voice.get("file_id"):
        return (
            str(voice["file_id"]),
            str(voice.get("mime_type") or "audio/ogg"),
            int(voice.get("duration") or 0),
        )
    audio = msg.get("audio")
    if isinstance(audio, dict) and audio.get("file_id"):
        return (
            str(audio["file_id"]),
            str(audio.get("mime_type") or "audio/mpeg"),
            int(audio.get("duration") or 0),
        )
    return None


class InterviewListener:
    """
    Long-polls Telegram `getUpdates` for voice-note replies to tracked interview messages.
    Zero-idle NeonDB guarantee: never queries `STATE_DATABASE_URL` unless an update is a
    voice/audio reply in the target group chat.
    """

    def __init__(
        self,
        settings: Settings,
        state_store: StateStore,
        telegram_sender: TelegramSender,
        transcriber: InterviewTranscriber,
        config: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._settings = settings
        self._state_store = state_store
        self._telegram_sender = telegram_sender
        self._transcriber = transcriber
        cfg = dict(config or {})
        self._reply_window_hours = float(cfg.get("reply_window_hours", 168))
        self._poll_timeout_sec = max(5, int(cfg.get("poll_timeout_sec", 30)))
        self._reaction_emoji = str(cfg.get("reaction_emoji") or "🎙️")

    async def handle_message(self, msg: Dict[str, Any]) -> Optional[int]:
        """Inspect one incoming Telegram message; return updated interview ID or None if ignored."""
        chat = msg.get("chat") or {}
        if int(chat.get("id") or 0) != int(self._settings.telegram_chat_id):
            return None

        reply_to = msg.get("reply_to_message") or {}
        reply_to_id = reply_to.get("message_id")
        if reply_to_id is None:
            return None

        audio_meta = _extract_audio_meta(msg)
        if audio_meta is None:
            return None

        # Only now touch STATE_DATABASE_URL
        interview = await self._state_store.get_interview_by_message_id(int(reply_to_id))
        if interview is None:
            return None

        if interview.status != "awaiting_reply":
            return None

        sender = msg.get("from") or {}
        sender_id_raw = sender.get("id")
        sender_username = sender.get("username")
        if (
            sender_id_raw is None
            or interview.target_telegram_user_id is None
            or int(sender_id_raw) != int(interview.target_telegram_user_id)
        ):
            logger.info(
                "Ignoring voice reply from unauthorized user %s on interview %s (expected %s).",
                sender_id_raw,
                interview.id,
                interview.target_telegram_user_id,
            )
            return None

        if self._reply_window_hours > 0:
            asked_at = interview.asked_at
            if asked_at.tzinfo is None:
                asked_at = asked_at.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - asked_at) > timedelta(hours=self._reply_window_hours):
                logger.info(
                    "Ignoring expired voice reply on interview %s (older than %.1fh).",
                    interview.id,
                    self._reply_window_hours,
                )
                return None

        file_id, mime_type, duration_sec = audio_meta
        msg_id = int(msg["message_id"])

        logger.info(
            "Detected authorized voice note on interview %s (match=%s, q=%s) from user %s (%ds, %s).",
            interview.id,
            interview.match_id,
            interview.question_index,
            sender_id_raw,
            duration_sec,
            mime_type,
        )

        audio_bytes, _remote_path = await self._telegram_sender.download_file_bytes(file_id)
        tr_result = await self._transcriber.transcribe_and_translate(audio_bytes, mime_type)

        assert interview.id is not None
        updated = await self._state_store.record_interview_answer(
            interview.id,
            reply_message_id=msg_id,
            responder_telegram_user_id=int(sender_id_raw),
            responder_telegram_username=str(sender_username) if sender_username else None,
            audio_file_id=file_id,
            audio_mime_type=mime_type,
            audio_duration_sec=duration_sec,
            transcript_original=tr_result.transcript_original,
            transcript_english=tr_result.transcript_english,
            transcription_model=tr_result.transcription_model,
            translation_model=tr_result.translation_model,
        )
        if not updated:
            logger.info("Interview %s was already answered concurrently; skipping.", interview.id)
            return None

        logger.info(
            "Saved interview %s answer (transcribed=%s, translated=%s).",
            interview.id,
            tr_result.transcription_model,
            tr_result.translation_model,
        )
        responder_label = (
            f"{interview.target_player_name} (@{sender_username})"
            if sender_username
            else f"{interview.target_player_name} (tg_id={sender_id_raw})"
        )
        print(
            f"\n=== INTERVIEW RESPONSE SAVED (id={interview.id}, match={interview.match_id}, Q{interview.question_index}/3) ===\n"
            f"Responder: {responder_label} ({interview.target_team_name}) | {duration_sec}s\n"
            f"Question ({interview.question_angle}): {interview.question_text}\n"
            f"[Original ({tr_result.transcription_model})]\n{tr_result.transcript_original}\n\n"
            f"[English ({tr_result.translation_model})]\n{tr_result.transcript_english}\n"
            f"=========================================================================",
            flush=True,
        )
        await self._telegram_sender.set_message_reaction(msg_id, self._reaction_emoji)
        return interview.id

    async def run_forever(self, *, max_seconds: Optional[float] = None) -> None:
        """Continuously long-poll Telegram for voice-note replies."""
        try:
            wh_info = await self._telegram_sender.get_webhook_info()
            webhook_url = str(wh_info.get("url") or "").strip()
            if webhook_url:
                logger.error(
                    "Commentary bot has an active webhook (%s); InterviewListener getUpdates polling disabled.",
                    webhook_url,
                )
                return
        except Exception:
            logger.exception("Failed to check webhook status before starting InterviewListener.")

        # Start at offset=0 so replies sent during a brief FadeHost restart are still delivered.
        # Atomic `status = 'awaiting_reply'` updates keep re-seen messages completely idempotent.
        offset = 0
        backoff_steps = (3.0, 10.0, 30.0)
        error_streak = 0
        started_at = asyncio.get_running_loop().time()

        logger.info(
            "InterviewListener started for chat %s (poll_timeout=%ds, reply_window=%.0fh).",
            self._settings.telegram_chat_id,
            self._poll_timeout_sec,
            self._reply_window_hours,
        )

        while True:
            poll_timeout = self._poll_timeout_sec
            if max_seconds is not None and max_seconds > 0:
                remaining = max_seconds - (asyncio.get_running_loop().time() - started_at)
                if remaining <= 0:
                    logger.info("InterviewListener reached max_seconds=%.1f; stopping.", max_seconds)
                    return
                poll_timeout = max(1, min(poll_timeout, int(remaining)))

            try:
                updates = await self._telegram_sender.get_updates(
                    offset=offset,
                    timeout=poll_timeout,
                    allowed_updates=("message",),
                )
                error_streak = 0
            except asyncio.CancelledError:
                logger.info("InterviewListener cancelled cleanly; shutting down.")
                raise
            except Exception as exc:
                delay = backoff_steps[min(error_streak, len(backoff_steps) - 1)]
                error_streak += 1
                logger.warning(
                    "InterviewListener polling error (streak=%d): %s; retrying in %.0fs.",
                    error_streak,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)
                continue

            for upd in updates:
                if "update_id" in upd:
                    offset = int(upd["update_id"]) + 1
                msg = upd.get("message")
                if not isinstance(msg, dict):
                    continue
                try:
                    await self.handle_message(msg)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception(
                        "Error processing Telegram message %s in InterviewListener.",
                        msg.get("message_id"),
                    )
