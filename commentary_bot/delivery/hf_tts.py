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
_PRESERVED_ACRONYMS = frozenset({"MVP", "VAR", "UCL", "PSG", "EPL", "USA", "FIFA", "UEFA"})


def _normalize_all_caps_word(match: re.Match[str]) -> str:
    word = match.group(0)
    if word in _PRESERVED_ACRONYMS:
        return word
    return word.title()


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
        # Convert ALL-CAPS words (3+ letters) to Title Case so F5-TTS doesn't spell them out as acronyms
        txt = re.sub(r"\b[A-Z]{3,}\b", _normalize_all_caps_word, txt)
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
        hf_tokens: Optional[Any] = None,
        endpoint: str = "/synthesize_script",
        timeout_sec: float = 240.0,
        attempts: int = 2,
        backoff_sec: float = 4.0,
    ) -> None:
        self._space_url = (space_url or DEFAULT_HF_SPACE_URL).rstrip("/")
        self._tokens: List[Tuple[str, str]] = []
        seen: set[str] = set()
        if isinstance(hf_tokens, Mapping):
            for idx, tok in sorted(hf_tokens.items()):
                cleaned = str(tok or "").strip()
                if cleaned and cleaned not in seen:
                    self._tokens.append((f"#{idx}", cleaned))
                    seen.add(cleaned)
        elif hf_tokens:
            for pos, tok in enumerate(hf_tokens, start=1):
                cleaned = str(tok or "").strip()
                if cleaned and cleaned not in seen:
                    self._tokens.append((f"#{pos}", cleaned))
                    seen.add(cleaned)
        single = (hf_token or "").strip()
        if single and single not in seen:
            self._tokens.insert(0, ("#1", single))
            seen.add(single)
        if not self._tokens:
            self._tokens.append(("anon", ""))
        self._hf_token = self._tokens[0][1]
        self._endpoint_name = endpoint.strip().lstrip("/")
        self._timeout_sec = max(30.0, float(timeout_sec))
        self._attempts = max(1, int(attempts))
        self._backoff_sec = max(0.5, float(backoff_sec))

    def _redact(self, msg: str) -> str:
        out = msg
        for _label, tok in self._tokens:
            if tok and tok in out:
                out = out.replace(tok, "<REDACTED_HF_TOKEN>")
        return out

    def _headers(self, *, token: str = "", json_body: bool = False) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        if json_body:
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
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

    async def _call_once(self, script_json: str, token: str = "") -> Tuple[bytes, str]:
        submit_url = f"{self._space_url}/gradio_api/call/{self._endpoint_name}"
        payload = {"data": [script_json]}

        async with httpx.AsyncClient(timeout=self._timeout_sec, follow_redirects=True) as client:
            # Step 1: Submit job to Gradio queue
            submit_resp = await client.post(
                submit_url,
                headers=self._headers(token=token, json_body=True),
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

            async with client.stream("GET", stream_url, headers=self._headers(token=token)) as stream_resp:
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
            audio_resp = await client.get(mp3_url, headers=self._headers(token=token))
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
        """Sanitize `turns`, call `/synthesize_script` with token fallback & retries, and return `(mp3_bytes, preview)`."""
        cleaned = sanitize_hf_turns(turns, allowed_speakers=allowed_speakers)
        script_json = json.dumps(cleaned, ensure_ascii=False)

        last_err = "Unknown HF TTS error"
        for tok_idx, (tok_label, tok_val) in enumerate(self._tokens):
            has_next_token = tok_idx + 1 < len(self._tokens)
            for attempt in range(1, self._attempts + 1):
                try:
                    logger.info(
                        "HF TTS synthesizing %d turns via %s/%s (token %s, attempt %d/%d)...",
                        len(cleaned),
                        self._space_url,
                        self._endpoint_name,
                        tok_label,
                        attempt,
                        self._attempts,
                    )
                    return await self._call_once(script_json, token=tok_val)
                except (httpx.TransportError, httpx.HTTPStatusError, RuntimeError) as exc:
                    is_http_4xx = isinstance(exc, httpx.HTTPStatusError) and 400 <= exc.response.status_code < 500
                    is_error_event = isinstance(exc, RuntimeError) and "error event" in str(exc).lower()
                    last_err = self._redact(f"{type(exc).__name__}: {exc}")
                    if attempt < self._attempts and not is_http_4xx and not is_error_event:
                        wait_sec = self._backoff_sec * attempt
                        logger.warning(
                            "HF TTS token %s attempt %d/%d failed (%s); retrying in %.1fs...",
                            tok_label,
                            attempt,
                            self._attempts,
                            last_err,
                            wait_sec,
                        )
                        await asyncio.sleep(wait_sec)
                        continue
                    if has_next_token:
                        next_label = self._tokens[tok_idx + 1][0]
                        logger.warning(
                            "HF TTS token %s failed (%s); falling back to token %s...",
                            tok_label,
                            last_err,
                            next_label,
                        )
                    break

        raise RuntimeError(
            f"HF Voice Studio synthesis failed across {len(self._tokens)} token(s): {last_err}"
        )
