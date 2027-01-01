"""Atomic Gemini API runner executing per-stage Model -> API Key -> Effort -> Attempts waterfalls."""

import asyncio
from dataclasses import dataclass
import logging
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, TypeVar, Union

from google import genai
from google.genai import types

from commentary_bot.features.models import EffortPolicy, StagePolicy

logger = logging.getLogger(__name__)

T = TypeVar("T")

SAFETY_FINISH_REASONS = {"SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "RECITATION"}

DEFAULT_EFFORT_TIMEOUT_SEC: Dict[str, float] = {
    "OFF": 30.0,
    "DEFAULT": 55.0,
    "UNSPECIFIED": 55.0,
    "MINIMAL": 25.0,
    "LOW": 30.0,
    "MEDIUM": 55.0,
    "HIGH": 85.0,
    "XHIGH": 110.0,
}
DEFAULT_AUDIO_TIMEOUT_SEC = 60.0

DEFAULT_SAFETY_REWRITE_PROMPT = (
    "Rewrite the football banter using clever sarcasm and wordplay so it stays within safety filters, "
    "and return ONLY the requested output format."
)


@dataclass(frozen=True)
class ToolTurnResult:
    """Result of a single atomic tool-calling turn."""

    function_calls: Tuple[Any, ...]
    model_content: Optional[types.Content]


@dataclass(frozen=True)
class TextTurnResult:
    """Result of a single atomic text/JSON generation turn including winning model & effort metadata."""

    text: str
    model: str
    effort: str
    key_id: int

    @property
    def writer_model_label(self) -> str:
        return f"{self.model}:{self.effort}" if self.effort else self.model


@dataclass(frozen=True)
class _WaterfallOutcome:
    value: Any
    model: str
    effort: str
    key_id: int


def _format_exc_summary(exc: Exception, max_len: int = 220) -> str:
    """Return a concise single-line exception summary including HTTP code when present."""
    name = type(exc).__name__
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    detail = " ".join(str(exc).split())
    if len(detail) > max_len:
        detail = detail[: max_len - 3] + "..."
    prefix = f"{name}({code})" if code is not None else name
    return f"{prefix}: {detail}" if detail else prefix


def _resolve_thinking_level(raw_level: Optional[str]) -> Optional[types.ThinkingLevel]:
    """Map an effort level string (e.g. 'HIGH', 'LOW', 'OFF') to `types.ThinkingLevel` or None."""
    if not raw_level:
        return None
    normalized = str(raw_level).strip().upper()
    if normalized in ("", "NONE", "OFF", "UNSPECIFIED", "DEFAULT"):
        return None
    mapping = {
        "MINIMAL": types.ThinkingLevel.MINIMAL,
        "LOW": types.ThinkingLevel.LOW,
        "MEDIUM": types.ThinkingLevel.MEDIUM,
        "HIGH": types.ThinkingLevel.HIGH,
        "XHIGH": types.ThinkingLevel.XHIGH,
    }
    return mapping.get(normalized)


def _is_unsupported_thinking_error(exc: Exception) -> bool:
    """Detect 400 INVALID_ARGUMENT errors when a model does not support `thinking_config` or a level."""
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    msg = str(exc).upper()
    return (code == 400 or "INVALID_ARGUMENT" in msg) and "THINKING" in msg


def _is_transient_or_quota_error(exc: Exception) -> bool:
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError)):
        return True
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if code in (408, 429, 500, 502, 503, 504):
        return True
    msg = str(exc).upper()
    return any(
        token in msg
        for token in (
            "429",
            "500",
            "502",
            "503",
            "504",
            "RESOURCE_EXHAUSTED",
            "UNAVAILABLE",
            "DEADLINE_EXCEEDED",
            "TIMEOUT",
            "CONNECTION",
        )
    )


def _is_daily_quota_error(exc: Exception) -> bool:
    """Detect exhausted daily RPD quota so we skip remaining efforts on that `(model, key)` immediately."""
    msg = str(exc).upper()
    if "429" not in msg and "RESOURCE_EXHAUSTED" not in msg and getattr(exc, "code", None) != 429:
        return False
    return any(
        marker in msg
        for marker in (
            "PERDAY",
            "PER_DAY",
            "PER DAY",
            "REQUESTS_PER_MODEL_PER_DAY",
            "DAILY",
        )
    )


def _extract_text_and_reason(response: Any) -> Tuple[str, Optional[str]]:
    """Safely extract response text and finish_reason without raising ValueError."""
    finish_reason: Optional[str] = None
    candidates = getattr(response, "candidates", None) or []
    if candidates:
        raw_reason = getattr(candidates[0], "finish_reason", None)
        if raw_reason is not None:
            finish_reason = str(getattr(raw_reason, "name", raw_reason)).upper()

    try:
        text = (response.text or "").strip()
    except Exception:
        text = ""
    return text, finish_reason


def _extract_audio_bytes(response: Any) -> bytes:
    """Extract inline audio bytes from a Gemini TTS response."""
    candidates = getattr(response, "candidates", None) or []
    for cand in candidates:
        content = getattr(cand, "content", None)
        parts = getattr(content, "parts", None) or []
        for part in parts:
            inline = getattr(part, "inline_data", None)
            data = getattr(inline, "data", None) if inline is not None else None
            if isinstance(data, (bytes, bytearray)) and data:
                return bytes(data)
    raise RuntimeError("Gemini audio response contained no inline audio bytes.")


def _timeout_for_effort(
    effort: EffortPolicy,
    stage_policy: StagePolicy,
    *,
    is_audio: bool = False,
) -> float:
    if effort.timeout_sec is not None:
        return effort.timeout_sec
    if stage_policy.timeout_sec is not None:
        return stage_policy.timeout_sec
    if is_audio:
        return DEFAULT_AUDIO_TIMEOUT_SEC
    return DEFAULT_EFFORT_TIMEOUT_SEC.get(effort.level.upper(), 55.0)


class GeminiRunner:
    """
    Stateless key-pool + atomic stage waterfall runner.
    Knows zero feature workflow logic — executes individual `call_tools`, `call_text`,
    and `call_audio` calls following each stage's `Model -> API Key -> Effort -> Attempts` policy.
    """

    def __init__(self, api_keys: Union[Mapping[int, str], Sequence[str]]) -> None:
        indexed: Dict[int, str] = {}
        if isinstance(api_keys, Mapping):
            for k, v in sorted(api_keys.items(), key=lambda kv: int(kv[0])):
                cleaned = str(v or "").strip()
                if cleaned:
                    indexed[int(k)] = cleaned
        else:
            next_idx = 1
            for item in api_keys:
                for sub in str(item or "").split(","):
                    cleaned = sub.strip()
                    if cleaned:
                        indexed[next_idx] = cleaned
                        next_idx += 1

        if not indexed:
            raise ValueError("At least one Gemini API key is required to initialize GeminiRunner.")

        self._clients: Dict[int, genai.Client] = {
            idx: genai.Client(api_key=key_val) for idx, key_val in indexed.items()
        }
        # Gemini TTS (`speechConfig` / `AUDIO` modality) requires `v1beta` in google-genai>=3.x.
        self._audio_clients: Dict[int, genai.Client] = {
            idx: genai.Client(api_key=key_val, http_options=types.HttpOptions(api_version="v1beta"))
            for idx, key_val in indexed.items()
        }

    @property
    def available_key_ids(self) -> Tuple[int, ...]:
        return tuple(self._clients.keys())

    def _resolve_active_keys(
        self,
        key_order: Sequence[int],
        *,
        is_audio: bool = False,
    ) -> List[Tuple[int, genai.Client]]:
        pool = self._audio_clients if is_audio else self._clients
        resolved = [(idx, pool[idx]) for idx in key_order if idx in pool]
        if resolved:
            return resolved
        return list(pool.items())

    async def _execute_waterfall(
        self,
        stage_policy: StagePolicy,
        stage_label: str,
        call_fn: Callable[[genai.Client, str, Optional[types.ThinkingLevel], float], Awaitable[T]],
        *,
        is_audio: bool = False,
    ) -> _WaterfallOutcome:
        """
        Execute `call_fn` across `Model -> API Key -> Effort -> Attempts`:
        - `503` / `500` / network errors: retry up to `effort.attempts` with backoff, then step down effort.
        - `TimeoutError`: skip remaining attempts on that slow effort immediately -> step down effort.
        - `429 PER_DAY`: skip remaining efforts on that `(model, key)` immediately -> jump to next API key.
        - `400 INVALID_ARGUMENT` (thinking unsupported): skip that effort (or retry once without thinking_config).
        """
        last_exc: Optional[Exception] = None

        for model_policy in stage_policy.models:
            keys = self._resolve_active_keys(
                model_policy.key_order or stage_policy.key_order,
                is_audio=is_audio,
            )

            for key_id, client in keys:
                skip_key = False

                for eff_idx, effort in enumerate(model_policy.efforts):
                    if skip_key:
                        break

                    thinking_level = _resolve_thinking_level(effort.level)
                    timeout_sec = _timeout_for_effort(effort, stage_policy, is_audio=is_audio)
                    is_last_effort_for_model = eff_idx + 1 >= len(model_policy.efforts)

                    for attempt in range(1, effort.attempts + 1):
                        try:
                            result = await call_fn(client, model_policy.model, thinking_level, timeout_sec)
                            logger.info(
                                "Stage '%s' succeeded via '%s' (key #%d, effort=%s, attempt %d/%d).",
                                stage_label,
                                model_policy.model,
                                key_id,
                                effort.level,
                                attempt,
                                effort.attempts,
                            )
                            return _WaterfallOutcome(
                                value=result,
                                model=model_policy.model,
                                effort=effort.level,
                                key_id=key_id,
                            )
                        except Exception as exc:
                            last_exc = exc

                            # 1. Model does not support this thinking level (or thinking_config at all)
                            if thinking_level is not None and _is_unsupported_thinking_error(exc):
                                if is_last_effort_for_model:
                                    logger.info(
                                        "Model '%s' rejected effort=%s; retrying without thinking_config.",
                                        model_policy.model,
                                        effort.level,
                                    )
                                    try:
                                        result = await call_fn(client, model_policy.model, None, timeout_sec)
                                        logger.info(
                                            "Stage '%s' succeeded via '%s' (key #%d, effort=DEFAULT).",
                                            stage_label,
                                            model_policy.model,
                                            key_id,
                                        )
                                        return _WaterfallOutcome(
                                            value=result,
                                            model=model_policy.model,
                                            effort="DEFAULT",
                                            key_id=key_id,
                                        )
                                    except Exception as fallback_exc:
                                        last_exc = fallback_exc
                                        exc = fallback_exc
                                else:
                                    logger.info(
                                        "Model '%s' does not support effort=%s; stepping down immediately.",
                                        model_policy.model,
                                        effort.level,
                                    )
                                    break

                            # 2. Exhausted daily RPD quota on this (model, key) -> jump straight to next API key
                            if _is_daily_quota_error(exc):
                                logger.warning(
                                    "Daily RPD quota exhausted in '%s' on '%s' (key #%d); jumping to next API key.",
                                    stage_label,
                                    model_policy.model,
                                    key_id,
                                )
                                skip_key = True
                                break

                            # 3. Timeout on high thinking -> do not waste another full timeout at same effort
                            if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
                                logger.warning(
                                    "Stage '%s' timed out after %.0fs on '%s' (key #%d, effort=%s); stepping to next candidate.",
                                    stage_label,
                                    timeout_sec,
                                    model_policy.model,
                                    key_id,
                                    effort.level,
                                )
                                break

                            # 4. Non-transient error (e.g. empty output or invalid request) -> move to next candidate
                            if not _is_transient_or_quota_error(exc):
                                logger.warning(
                                    "Stage '%s' failed on '%s' (key #%d, effort=%s) (%s); moving to next candidate.",
                                    stage_label,
                                    model_policy.model,
                                    key_id,
                                    effort.level,
                                    _format_exc_summary(exc),
                                )
                                break

                            # 5. Transient 503/500/429-RPM/network error -> retry up to `effort.attempts`
                            if attempt < effort.attempts:
                                backoff = stage_policy.backoff_sec * attempt
                                logger.warning(
                                    "Transient Gemini error in '%s' on '%s' (key #%d, effort=%s) attempt %d/%d (%s); retrying in %.1fs...",
                                    stage_label,
                                    model_policy.model,
                                    key_id,
                                    effort.level,
                                    attempt,
                                    effort.attempts,
                                    _format_exc_summary(exc),
                                    backoff,
                                )
                                if backoff > 0:
                                    await asyncio.sleep(backoff)
                            else:
                                logger.warning(
                                    "Stage '%s' exhausted %d/%d attempts on '%s' (key #%d, effort=%s) (%s); stepping to next candidate.",
                                    stage_label,
                                    effort.attempts,
                                    effort.attempts,
                                    model_policy.model,
                                    key_id,
                                    effort.level,
                                    _format_exc_summary(exc),
                                )

        assert last_exc is not None
        raise last_exc

    async def call_tools(
        self,
        contents: Any,
        *,
        system_prompt: str,
        tools: Sequence[Callable[..., Any]],
        stage_policy: StagePolicy,
        allowed_function_names: Optional[Sequence[str]] = None,
        mode: str = "ANY",
        temperature_override: Optional[float] = None,
        stage_label: Optional[str] = None,
    ) -> ToolTurnResult:
        """Execute ONE atomic function-calling turn (stateless across key/model failovers)."""
        tool_list = list(tools)
        temp = temperature_override if temperature_override is not None else stage_policy.temperature
        fc_kwargs: Dict[str, Any] = {"mode": mode}
        if allowed_function_names:
            fc_kwargs["allowed_function_names"] = list(allowed_function_names)

        async def _once(
            client: genai.Client,
            model_name: str,
            thinking_level: Optional[types.ThinkingLevel],
            timeout_sec: float,
        ) -> ToolTurnResult:
            cfg_kwargs: Dict[str, Any] = {
                "system_instruction": system_prompt,
                "tools": tool_list,
                "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True),
                "tool_config": types.ToolConfig(
                    function_calling_config=types.FunctionCallingConfig(**fc_kwargs)
                ),
                "temperature": temp,
            }
            if thinking_level is not None:
                cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=thinking_level)

            resp = await asyncio.wait_for(
                client.aio.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(**cfg_kwargs),
                ),
                timeout=timeout_sec,
            )
            fcs = tuple(getattr(resp, "function_calls", None) or ())
            candidates = getattr(resp, "candidates", None) or []
            model_content = getattr(candidates[0], "content", None) if candidates else None
            return ToolTurnResult(function_calls=fcs, model_content=model_content)

        outcome = await self._execute_waterfall(
            stage_policy=stage_policy,
            stage_label=stage_label or stage_policy.name,
            call_fn=_once,
        )
        return outcome.value

    async def call_text_with_meta(
        self,
        contents: Any,
        *,
        system_prompt: str,
        stage_policy: StagePolicy,
        temperature_override: Optional[float] = None,
        safety_rewrite_prompt: Optional[str] = DEFAULT_SAFETY_REWRITE_PROMPT,
        stage_label: Optional[str] = None,
    ) -> TextTurnResult:
        """
        Execute ONE atomic text/JSON generation turn and return text + winning model/effort metadata.
        Accepts either a single prompt string or a multi-turn `contents` list (for studio debates).
        """
        temp = temperature_override if temperature_override is not None else stage_policy.temperature

        async def _once(
            client: genai.Client,
            model_name: str,
            thinking_level: Optional[types.ThinkingLevel],
            timeout_sec: float,
        ) -> str:
            def _make_cfg(t: float) -> types.GenerateContentConfig:
                kwargs: Dict[str, Any] = {
                    "system_instruction": system_prompt,
                    "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True),
                    "temperature": t,
                }
                if thinking_level is not None:
                    kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=thinking_level)
                return types.GenerateContentConfig(**kwargs)

            if isinstance(contents, str):
                chat = client.aio.chats.create(model=model_name, config=_make_cfg(temp))
                response = await asyncio.wait_for(chat.send_message(contents), timeout=timeout_sec)
                text, finish_reason = _extract_text_and_reason(response)

                if not text and finish_reason in SAFETY_FINISH_REASONS and safety_rewrite_prompt:
                    logger.warning(
                        "Model '%s' blocked output (%s); retrying with platform-safe framing.",
                        model_name,
                        finish_reason,
                    )
                    retry_resp = await asyncio.wait_for(
                        chat.send_message(
                            safety_rewrite_prompt,
                            config=_make_cfg(max(0.7, temp - 0.15)),
                        ),
                        timeout=min(timeout_sec, 60.0),
                    )
                    text, finish_reason = _extract_text_and_reason(retry_resp)
            else:
                response = await asyncio.wait_for(
                    client.aio.models.generate_content(
                        model=model_name,
                        contents=list(contents),
                        config=_make_cfg(temp),
                    ),
                    timeout=timeout_sec,
                )
                text, finish_reason = _extract_text_and_reason(response)

                if not text and finish_reason in SAFETY_FINISH_REASONS and safety_rewrite_prompt:
                    logger.warning(
                        "Model '%s' blocked multi-turn output (%s); retrying with platform-safe framing.",
                        model_name,
                        finish_reason,
                    )
                    retry_contents = [*list(contents), safety_rewrite_prompt]
                    retry_resp = await asyncio.wait_for(
                        client.aio.models.generate_content(
                            model=model_name,
                            contents=retry_contents,
                            config=_make_cfg(max(0.7, temp - 0.15)),
                        ),
                        timeout=min(timeout_sec, 60.0),
                    )
                    text, finish_reason = _extract_text_and_reason(retry_resp)

            if not text:
                raise RuntimeError(
                    f"Gemini model '{model_name}' returned an empty response (finish_reason={finish_reason})."
                )
            return text

        outcome = await self._execute_waterfall(
            stage_policy=stage_policy,
            stage_label=stage_label or stage_policy.name,
            call_fn=_once,
        )
        return TextTurnResult(
            text=outcome.value,
            model=outcome.model,
            effort=outcome.effort,
            key_id=outcome.key_id,
        )

    async def call_text(
        self,
        contents: Any,
        *,
        system_prompt: str,
        stage_policy: StagePolicy,
        temperature_override: Optional[float] = None,
        safety_rewrite_prompt: Optional[str] = DEFAULT_SAFETY_REWRITE_PROMPT,
        stage_label: Optional[str] = None,
    ) -> str:
        """Backwards-compatible convenience wrapper returning only the generated text string."""
        turn = await self.call_text_with_meta(
            contents,
            system_prompt=system_prompt,
            stage_policy=stage_policy,
            temperature_override=temperature_override,
            safety_rewrite_prompt=safety_rewrite_prompt,
            stage_label=stage_label,
        )
        return turn.text

    async def call_audio(
        self,
        script_text: str,
        *,
        stage_policy: StagePolicy,
        voice_name: Optional[str] = None,
        multi_speaker_voices: Optional[Mapping[str, str]] = None,
        multi_speaker_turns: Optional[Sequence[Tuple[str, str, Optional[str]]]] = None,
        stage_label: Optional[str] = None,
    ) -> bytes:
        """
        Execute ONE atomic Gemini TTS audio generation turn (single-voice or multi-speaker).
        When `multi_speaker_turns` (`[(speaker, spoken_text, optional_style), ...]`) is supplied,
        automatically builds `Part(..., speech_metadata=SpeechMetadata(speaker, style))` payloads
        for Gemini 3.8+ TTS models (supporting 2–10 speakers + per-line acting style) while falling
        back cleanly to `script_text` for Gemini 2.5 TTS models.
        """
        chosen_voice = (voice_name or stage_policy.voice or "Kore").strip()

        def _build_speech_parts_content(
            turns: Sequence[Tuple[str, str, Optional[str]]],
        ) -> List[types.Content]:
            parts = [
                types.Part(
                    text=txt,
                    speech_metadata=types.SpeechMetadata(
                        speaker=spk,
                        style=(sty.strip() if sty and sty.strip() else None),
                    ),
                )
                for spk, txt, sty in turns
                if txt and txt.strip()
            ]
            return [types.Content(role="user", parts=parts)]

        async def _once(
            client: genai.Client,
            model_name: str,
            _thinking_level: Optional[types.ThinkingLevel],
            timeout_sec: float,
        ) -> bytes:
            use_multi = bool(multi_speaker_voices and len(multi_speaker_voices) >= 2)
            if use_multi and multi_speaker_voices is not None:
                speaker_cfgs = [
                    types.SpeakerVoiceConfig(
                        speaker=speaker,
                        voice_config=types.VoiceConfig(
                            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=v_name)
                        ),
                    )
                    for speaker, v_name in multi_speaker_voices.items()
                ]
                speech_cfg = types.SpeechConfig(
                    multi_speaker_voice_config=types.MultiSpeakerVoiceConfig(
                        speaker_voice_configs=speaker_cfgs
                    )
                )
            else:
                single_v = (
                    next(iter(multi_speaker_voices.values()))
                    if multi_speaker_voices and len(multi_speaker_voices) == 1
                    else chosen_voice
                )
                speech_cfg = types.SpeechConfig(
                    voice_config=types.VoiceConfig(
                        prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=single_v)
                    )
                )

            cfg = types.GenerateContentConfig(
                response_modalities=["AUDIO"],
                speech_config=speech_cfg,
            )

            prefer_parts = bool(
                use_multi
                and multi_speaker_turns
                and ("3.8" in model_name or "3.9" in model_name or "4" in model_name)
            )
            payload: Any = (
                _build_speech_parts_content(multi_speaker_turns)
                if prefer_parts and multi_speaker_turns is not None
                else script_text
            )

            try:
                resp = await asyncio.wait_for(
                    client.aio.models.generate_content(
                        model=model_name,
                        contents=payload,
                        config=cfg,
                    ),
                    timeout=timeout_sec,
                )
            except Exception as exc:
                # If a model (e.g. 3.1-flash-tts-preview) requires speech_metadata Parts too, auto-upgrade once
                if (
                    not prefer_parts
                    and use_multi
                    and multi_speaker_turns
                    and "speech_metadata" in str(exc).lower()
                ):
                    resp = await asyncio.wait_for(
                        client.aio.models.generate_content(
                            model=model_name,
                            contents=_build_speech_parts_content(multi_speaker_turns),
                            config=cfg,
                        ),
                        timeout=timeout_sec,
                    )
                else:
                    raise
            return _extract_audio_bytes(resp)

        outcome = await self._execute_waterfall(
            stage_policy=stage_policy,
            stage_label=stage_label or stage_policy.name,
            call_fn=_once,
            is_audio=True,
        )
        return outcome.value
