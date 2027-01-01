"""Async Gemini transcriber + English translator for Telegram voice notes."""

import asyncio
from dataclasses import dataclass
import logging
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from google import genai
from google.genai import types

logger = logging.getLogger(__name__)

DEFAULT_TRANSCRIPTION_MODELS: Tuple[Dict[str, Any], ...] = (
    {"model": "gemini-transcribe-1", "api_version": "v1beta", "include_prompt": False},
    {"model": "gemini-3.5-transcribe", "api_version": "v1beta", "include_prompt": False},
    {"model": "gemini-3.5-flash-lite", "api_version": None, "include_prompt": True},
    {"model": "gemini-2.5-flash", "api_version": None, "include_prompt": True},
    {"model": "gemini-3.6-flash", "api_version": None, "include_prompt": True},
)

DEFAULT_TRANSLATION_MODELS: Tuple[str, ...] = (
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash-lite",
    "gemini-3.6-flash",
)

TRANSCRIPTION_INSTRUCTION = (
    "Transcribe this voice note accurately verbatim. "
    "Preserve the speaker's natural phrasing, names, and football/gaming terms. "
    "Return only the plain-text transcription without extra commentary or timestamps."
)

TRANSLATION_INSTRUCTION = (
    "Translate the following player interview transcript into natural, accurate English. "
    "Preserve the speaker's tone, names, and football/gaming terms. "
    "If it is already entirely in English, return it cleaned up without changing its meaning. "
    "Return only the English translation without extra commentary.\n\n"
    "Transcript:\n"
)


@dataclass(frozen=True)
class TranscriptionResult:
    """Result of transcribing and translating one player voice note."""

    transcript_original: str
    transcript_english: str
    transcription_model: str
    translation_model: str


class InterviewTranscriber:
    """Runs Gemini transcription (v1beta `gemini-transcribe-1` first) and English translation off-thread."""

    def __init__(
        self,
        api_keys: Mapping[int, str],
        config: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self._api_keys: List[Tuple[int, str]] = [
            (int(k), str(v).strip())
            for k, v in sorted(api_keys.items())
            if str(v).strip()
        ]
        if not self._api_keys:
            raise RuntimeError("InterviewTranscriber requires at least one Gemini API key.")

        cfg = dict(config or {})
        raw_t_models = cfg.get("transcription_models")
        if isinstance(raw_t_models, Sequence) and raw_t_models:
            self._transcription_models: List[Tuple[str, Optional[str], bool]] = []
            for entry in raw_t_models:
                if isinstance(entry, Mapping) and entry.get("model"):
                    self._transcription_models.append(
                        (
                            str(entry["model"]).strip(),
                            str(entry["api_version"]).strip() if entry.get("api_version") else None,
                            bool(entry.get("include_prompt", False)),
                        )
                    )
        else:
            self._transcription_models = [
                (m["model"], m["api_version"], m["include_prompt"])
                for m in DEFAULT_TRANSCRIPTION_MODELS
            ]

        raw_tr_models = cfg.get("translation_models")
        if isinstance(raw_tr_models, Sequence) and raw_tr_models:
            self._translation_models = [str(m).strip() for m in raw_tr_models if str(m).strip()]
        else:
            self._translation_models = list(DEFAULT_TRANSLATION_MODELS)

    def _transcribe_sync(self, audio_bytes: bytes, mime_type: str) -> Tuple[str, str]:
        last_error: Optional[Exception] = None
        audio_part = types.Part.from_bytes(data=audio_bytes, mime_type=mime_type or "audio/ogg")

        for model, api_version, include_prompt in self._transcription_models:
            for key_id, api_key in self._api_keys:
                try:
                    kwargs: Dict[str, Any] = {"api_key": api_key}
                    if api_version:
                        kwargs["http_options"] = types.HttpOptions(api_version=api_version)
                    client = genai.Client(**kwargs)
                    contents: List[Any] = (
                        [TRANSCRIPTION_INSTRUCTION, audio_part]
                        if include_prompt
                        else [audio_part]
                    )
                    response = client.models.generate_content(model=model, contents=contents)
                    text = (response.text or "").strip()
                    if text:
                        return text, f"{model} (key #{key_id})"
                    last_error = RuntimeError(f"Empty transcription from {model} (key #{key_id})")
                except Exception as exc:
                    last_error = exc
                    logger.warning(
                        "Interview transcription failed with %s (key #%d): %s",
                        model,
                        key_id,
                        exc,
                    )

        raise RuntimeError(f"All transcription attempts failed: {last_error}")

    def _translate_sync(self, transcript: str) -> Tuple[str, str]:
        last_error: Optional[Exception] = None
        prompt = f"{TRANSLATION_INSTRUCTION}{transcript}"

        for model in self._translation_models:
            for key_id, api_key in self._api_keys:
                try:
                    client = genai.Client(api_key=api_key)
                    response = client.models.generate_content(model=model, contents=[prompt])
                    text = (response.text or "").strip()
                    if text:
                        return text, f"{model} (key #{key_id})"
                    last_error = RuntimeError(f"Empty translation from {model} (key #{key_id})")
                except Exception as exc:
                    last_error = exc
                    logger.warning(
                        "Interview translation failed with %s (key #%d): %s",
                        model,
                        key_id,
                        exc,
                    )

        # Fallback: preserve verbatim transcript instead of dropping a player's voice note
        logger.error("All translation attempts failed (%s); falling back to original text.", last_error)
        return transcript, "fallback_original"

    async def transcribe_and_translate(
        self,
        audio_bytes: bytes,
        mime_type: str = "audio/ogg",
    ) -> TranscriptionResult:
        transcript_original, t_model = await asyncio.to_thread(
            self._transcribe_sync,
            audio_bytes,
            mime_type,
        )
        transcript_english, tr_model = await asyncio.to_thread(
            self._translate_sync,
            transcript_original,
        )
        return TranscriptionResult(
            transcript_original=transcript_original,
            transcript_english=transcript_english,
            transcription_model=t_model,
            translation_model=tr_model,
        )
