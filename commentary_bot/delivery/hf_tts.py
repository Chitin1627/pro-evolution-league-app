"""Async httpx client for the Pundit Voice Studio Hugging Face Space (Gradio queue REST/SSE)."""

import asyncio
import json
import logging
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import httpx

logger = logging.getLogger(__name__)

DEFAULT_HF_SPACE_URL = "https://proudsoda-pundit-voice-studio.hf.space"
DEFAULT_ALLOWED_SPEAKERS: Tuple[str, ...] = ("Kate", "Thierry", "Roy", "Zlatan")


def sanitize_hf_turns(
    turns: Sequence[Mapping[str, Any]],
    allowed_speakers: Sequence[str] = DEFAULT_ALLOWED_SPEAKERS,
) -> List[Dict[str, Any]]:
    """
    Validate and normalize debate turns for `/synthesize_script`:
    - `speaker` must exactly match one of `allowed_speakers` (case-insensitive map to canonical)
    - `text` strips stage tags/em-dashes (`—` / `--`) so the HF TTS voice stays natural
    - `pause_after_ms` clamped to [250, 600]
    - `interrupt` coerced to bool
    """
    canonical = {s.lower(): s for s in allowed_speakers}
    cleaned: List[Dict[str, Any]] = []

    for idx, raw in enumerate(turns):
        raw_spk = str(raw.get("speaker") or "").strip()
        spk = canonical.get(raw_spk.lower())
        if not spk:
            raise ValueError(
                f"Turn {idx}: unknown speaker '{raw_spk}'. Allowed: {list(allowed_speakers)}"
            )

        txt = str(raw.get("text") or "").strip()
        # Strip bracketed/asterisk stage cues
        txt = re.sub(r"\[[^\]]*\]|\*+", "", txt)
        # Replace ellipses and long dashes with a single short comma breath (avoids long F5-TTS pauses)
        txt = re.sub(r"\s*(?:…|\.{2,}|—|–|--+)\s*", ", ", txt)
        # Collapse repeated/mixed terminal punctuation (!! -> !, ?? -> ?, ?! / !? -> ?)
        txt = re.sub(r"[!?]*\?[!?]*", "?", txt)
        txt = re.sub(r"!{2,}", "!", txt)
        # Replace score-word hyphens with spaces (six-zero -> six zero) and fuse other word hyphens (Ibra-himo-vic -> Ibrahimovic)
        _num_word = r"(?:zero|nil|one|two|three|four|five|six|seven|eight|nine|ten|\d+)"
        txt = re.sub(rf"\b({_num_word})-({_num_word})\b", r"\1 \2", txt, flags=re.IGNORECASE)
        txt = re.sub(r"(?<=[A-Za-z])-(?=[A-Za-z])", "", txt)
        # Clean spacing around punctuation and collapse duplicate commas
        txt = re.sub(r",\s*,+", ", ", txt)
        txt = re.sub(r"\s+([,?.!])", r"\1", txt)
        txt = re.sub(r"^[,;\s]+|[,;\s]+$", "", txt)
        txt = re.sub(r"\s{2,}", " ", txt).strip()
        if not txt:
            continue

        try:
            pause_ms = int(raw.get("pause_after_ms", 280))
        except (TypeError, ValueError):
            pause_ms = 280
        pause_ms = max(250, min(320, pause_ms))

        cleaned.append(
            {
                "speaker": spk,
                "text": txt,
                "pause_after_ms": pause_ms,
                "interrupt": bool(raw.get("interrupt", False)),
            }
        )

    # Tighten pause right before any interrupting turn so cut-ins feel instant
    for idx in range(1, len(cleaned)):
        if cleaned[idx]["interrupt"]:
            cleaned[idx - 1]["pause_after_ms"] = 250

    if not cleaned:
        raise ValueError("HF TTS script has no valid spoken turns after sanitization.")
    return cleaned


class HFVoiceStudioClient:
    """Lightweight async Gradio queue client for Pundit Voice Studio `/synthesize_script`."""

    def __init__(
        self,
        space_url: str = DEFAULT_HF_SPACE_URL,
        hf_token: str = "",
        endpoint: str = "/synthesize_script",
        timeout_sec: float = 240.0,
        attempts: int = 2,
        backoff_sec: float = 4.0,
    ) -> None:
        self._space_url = (space_url or DEFAULT_HF_SPACE_URL).rstrip("/")
        self._hf_token = (hf_token or "").strip()
        self._endpoint_name = endpoint.strip().lstrip("/")
        self._timeout_sec = max(30.0, float(timeout_sec))
        self._attempts = max(1, int(attempts))
        self._backoff_sec = max(0.5, float(backoff_sec))

    def _redact(self, msg: str) -> str:
        if self._hf_token and self._hf_token in msg:
            return msg.replace(self._hf_token, "<REDACTED_HF_TOKEN>")
        return msg

    def _headers(self, *, json_body: bool = False) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        if json_body:
            headers["Content-Type"] = "application/json"
        if self._hf_token:
            headers["Authorization"] = f"Bearer {self._hf_token}"
        return headers

    def _resolve_file_url(self, file_item: Any) -> str:
        if isinstance(file_item, dict):
            url = str(file_item.get("url") or "").strip()
            if url:
                return url
            path = str(file_item.get("path") or "").strip()
            if path:
                return f"{self._space_url}/gradio_api/file={path}"
        elif isinstance(file_item, str) and file_item.strip():
            s = file_item.strip()
            if s.startswith("http://") or s.startswith("https://"):
                return s
            return f"{self._space_url}/gradio_api/file={s}"
        raise RuntimeError(f"Unexpected Gradio audio file payload: {file_item!r}")

    async def _call_once(self, script_json: str) -> Tuple[bytes, str]:
        submit_url = f"{self._space_url}/gradio_api/call/{self._endpoint_name}"
        payload = {"data": [script_json]}

        async with httpx.AsyncClient(timeout=self._timeout_sec, follow_redirects=True) as client:
            # Step 1: Submit job to Gradio queue
            submit_resp = await client.post(
                submit_url,
                headers=self._headers(json_body=True),
                json=payload,
            )
            submit_resp.raise_for_status()
            submit_data = submit_resp.json()
            event_id = str(submit_data.get("event_id") or "").strip()
            if not event_id:
                raise RuntimeError(f"Gradio submit response missing event_id: {submit_data!r}")

            # Step 2: Stream SSE events until `complete` or `error`
            stream_url = f"{submit_url}/{event_id}"
            completed_data: Optional[List[Any]] = None
            current_event = ""

            async with client.stream("GET", stream_url, headers=self._headers()) as stream_resp:
                stream_resp.raise_for_status()
                async for raw_line in stream_resp.aiter_lines():
                    line = raw_line.strip()
                    if not line:
                        continue
                    if line.startswith("event:"):
                        current_event = line.split(":", 1)[1].strip().lower()
                    elif line.startswith("data:"):
                        raw_data = line.split(":", 1)[1].strip()
                        if current_event == "error":
                            raise RuntimeError(
                                f"HF Space returned error event: {self._redact(raw_data)}. "
                                "Check HF_TOKEN (ZeroGPU quota) or Space status."
                            )
                        if current_event == "complete":
                            parsed = json.loads(raw_data)
                            if not isinstance(parsed, list) or not parsed:
                                raise RuntimeError(f"Unexpected Gradio complete data: {raw_data[:300]}")
                            completed_data = parsed
                            break

            if completed_data is None:
                raise RuntimeError("HF Space SSE stream ended without a 'complete' event.")

            mp3_url = self._resolve_file_url(completed_data[0])
            transcript_preview = str(completed_data[1]) if len(completed_data) > 1 else ""

            # Step 3: Download the synthesized MP3
            audio_resp = await client.get(mp3_url, headers=self._headers())
            audio_resp.raise_for_status()
            audio_bytes = audio_resp.content
            if not audio_bytes:
                raise RuntimeError("Downloaded MP3 from HF Space is empty.")
            return audio_bytes, transcript_preview

    async def synthesize_script(
        self,
        turns: Sequence[Mapping[str, Any]],
        allowed_speakers: Sequence[str] = DEFAULT_ALLOWED_SPEAKERS,
    ) -> Tuple[bytes, str]:
        """Sanitize `turns`, call `/synthesize_script` with retries, and return `(mp3_bytes, preview)`."""
        cleaned = sanitize_hf_turns(turns, allowed_speakers=allowed_speakers)
        script_json = json.dumps(cleaned, ensure_ascii=False)

        last_err = "Unknown HF TTS error"
        for attempt in range(1, self._attempts + 1):
            try:
                logger.info(
                    "HF TTS synthesizing %d turns via %s/%s (attempt %d/%d, token=%s)...",
                    len(cleaned),
                    self._space_url,
                    self._endpoint_name,
                    attempt,
                    self._attempts,
                    "set" if self._hf_token else "anon",
                )
                return await self._call_once(script_json)
            except (httpx.TransportError, httpx.HTTPStatusError, RuntimeError) as exc:
                is_http_4xx = isinstance(exc, httpx.HTTPStatusError) and 400 <= exc.response.status_code < 500
                last_err = self._redact(f"{type(exc).__name__}: {exc}")
                if attempt < self._attempts and not is_http_4xx:
                    wait_sec = self._backoff_sec * attempt
                    logger.warning(
                        "HF TTS attempt %d/%d failed (%s); retrying in %.1fs...",
                        attempt,
                        self._attempts,
                        last_err,
                        wait_sec,
                    )
                    await asyncio.sleep(wait_sec)
                    continue
                break

        raise RuntimeError(f"HF Voice Studio synthesis failed: {last_err}")
