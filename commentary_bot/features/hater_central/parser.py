"""Hater Central JSON extraction, `primary_targets` anti-drift guard, and X.com tweet framing helpers."""

import json
import logging
import random
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from commentary_bot.db.snapshot import SeasonSnapshot
from commentary_bot.features.base import FeatureResult

logger = logging.getLogger(__name__)


def _extract_json_block(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
        cleaned = cleaned.strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        return cleaned[start : end + 1]
    return cleaned


def normalize_prefixed_target(target: str, snapshot: SeasonSnapshot) -> Optional[str]:
    """Normalize raw target token into exact canonical `team:<Name>` or `player:<Name>` using SeasonSnapshot."""
    raw = str(target or "").strip()
    if not raw:
        return None
    prefix = ""
    bare = raw
    if ":" in raw:
        p, b = raw.split(":", 1)
        prefix = p.strip().lower()
        bare = b.strip().lstrip("@")
    else:
        bare = raw.lstrip("@")

    if prefix == "match":
        return f"match:{bare}" if bare else None

    if prefix == "team":
        tid = snapshot.resolve_team_id(bare)
        if tid is not None:
            return f"team:{snapshot.teams_by_id[tid].name}"
        return f"team:{bare}" if bare else None

    if prefix == "player":
        uid = snapshot.resolve_player_id(bare)
        if uid is not None:
            return f"player:{snapshot.players_by_id[uid].name}"
        return f"player:{bare}" if bare else None

    uid = snapshot.resolve_player_id(bare)
    if uid is not None:
        return f"player:{snapshot.players_by_id[uid].name}"
    tid = snapshot.resolve_team_id(bare)
    if tid is not None:
        return f"team:{snapshot.teams_by_id[tid].name}"
    return None


def infer_targets_from_text(text: str, snapshot: SeasonSnapshot) -> Tuple[str, ...]:
    """Fallback target detector when malformed JSON drops targets."""
    low = text.lower()
    found: List[str] = []
    for t in snapshot.teams:
        if t.name.lower() in low:
            found.append(f"team:{t.name}")
    for p in snapshot.players:
        if p.name.lower() in low or p.efootball_username.lower() in low:
            found.append(f"player:{p.name}")
    return tuple(found[:3])


def guard_primary_targets(
    raw_primary: Sequence[str],
    raw_focal: Sequence[str],
    text: str,
    snapshot: SeasonSnapshot,
) -> Tuple[str, ...]:
    """
    Enforce the anti-drift guard on `primary_targets`:
    1. Canonicalize all entries (`team:<ExactName>` / `player:<ExactName>`).
    2. If both `team:X` and any of `X`'s own players (`player:P`) appear, strip those own players.
    3. Cap to at most 2 canonical entries.
    """
    candidates: List[str] = []
    source = raw_primary if raw_primary else raw_focal
    for item in source:
        norm = normalize_prefixed_target(item, snapshot)
        if norm and norm not in candidates:
            candidates.append(norm)

    if not candidates:
        candidates.extend(infer_targets_from_text(text, snapshot))

    team_ids_present = set()
    for item in candidates:
        if item.startswith("team:"):
            tid = snapshot.resolve_team_id(item.split(":", 1)[1])
            if tid is not None:
                team_ids_present.add(tid)

    guarded: List[str] = []
    for item in candidates:
        if item.startswith("player:") and team_ids_present:
            uid = snapshot.resolve_player_id(item.split(":", 1)[1])
            if uid is not None and snapshot.player_to_team_id.get(uid) in team_ids_present:
                continue
        if item not in guarded:
            guarded.append(item)

    return tuple(guarded[:2])


def _coerce_targets(raw_targets: Any) -> Tuple[str, ...]:
    if isinstance(raw_targets, str):
        items = [s.strip() for s in raw_targets.split(",") if s.strip()]
        return tuple(items)
    if isinstance(raw_targets, (list, tuple, set)):
        return tuple(str(t).strip() for t in raw_targets if str(t).strip())
    return ()


def _coerce_slander_names(raw_slander: Any) -> Dict[str, str]:
    if not isinstance(raw_slander, Mapping):
        return {}
    cleaned: Dict[str, str] = {}
    for k, v in raw_slander.items():
        rk = str(k or "").strip().lstrip("@")
        rv = str(v or "").strip().lstrip("@")
        if rk and rv and rk.lower() != rv.lower():
            cleaned[rk] = rv
    return cleaned


def _unescape_json_string_fragment(fragment: str) -> str:
    """Safely unescape a regex-captured JSON string value without corrupting UTF-8 emojis."""
    try:
        return str(json.loads(f'"{fragment}"'))
    except Exception:
        return (
            fragment.replace("\\n", "\n")
            .replace("\\r", "\r")
            .replace("\\t", "\t")
            .replace('\\"', '"')
            .replace("\\\\", "\\")
        )


def _coerce_interview_ids(raw_ids: Any) -> Tuple[int, ...]:
    if not isinstance(raw_ids, (list, tuple, set)):
        return ()
    out: List[int] = []
    for item in raw_ids:
        try:
            val = int(item)
            if val > 0 and val not in out:
                out.append(val)
        except (TypeError, ValueError):
            continue
    return tuple(out)


def parse_llm_json(raw: str, default_format: str) -> FeatureResult:
    candidate = _extract_json_block(raw)
    try:
        data: Dict[str, Any] = json.loads(candidate)
        text = str(data.get("text") or "").strip()
        primary = _coerce_targets(data.get("primary_targets"))
        focal = _coerce_targets(data.get("focal_targets"))
        slander = _coerce_slander_names(data.get("slander_names"))
        angle = str(data.get("angle") or "general").strip()
        fmt = str(data.get("format_style") or default_format).strip()
        scratchpad = str(data.get("scratchpad") or "").strip()
        used_interview_ids = _coerce_interview_ids(data.get("used_interview_ids"))
        if text:
            return FeatureResult(
                text=text,
                primary_targets=primary,
                focal_targets=focal or primary,
                slander_names=slander,
                angle=angle,
                format_style=fmt,
                scratchpad=scratchpad,
                used_interview_ids=used_interview_ids,
            )
    except (json.JSONDecodeError, TypeError, ValueError):
        match = re.search(r'"text"\s*:\s*"((?:\\.|[^"\\])+)"', candidate)
        if match:
            unescaped = _unescape_json_string_fragment(match.group(1))
            return FeatureResult(
                text=unescaped.strip(),
                focal_targets=(),
                angle="general",
                format_style=default_format,
            )
        if "{" in raw and "scratchpad" in raw:
            raise RuntimeError("Gemini returned malformed JSON containing scratchpad; aborting post.")
        logger.warning("HaterCentral output was plain text rather than JSON; framing raw text.")

    if "{" in raw and ('"text"' in raw or '"focal_targets"' in raw or '"primary_targets"' in raw):
        raise RuntimeError("Gemini returned empty or unparseable JSON payload; aborting post.")

    return FeatureResult(
        text=_extract_json_block(raw),
        focal_targets=(),
        angle="general",
        format_style=default_format,
    )


def ensure_tweet_frame(text: str, handle_header: str = "Hater Central (@TheHaterCentral)") -> str:
    """Guarantee the tweet header, blank-line spacing, and engagement footer while preserving body breaks."""
    raw_lines = [ln.rstrip() for ln in text.strip().splitlines()]
    if not any(ln.strip() for ln in raw_lines):
        raise RuntimeError("Generated Hater Central post text is empty.")

    while raw_lines and not raw_lines[0].strip():
        raw_lines.pop(0)
    while raw_lines and not raw_lines[-1].strip():
        raw_lines.pop()

    if "@TheHaterCentral" not in raw_lines[0]:
        raw_lines.insert(0, handle_header)

    if "💬" not in raw_lines[-1] or "❤️" not in raw_lines[-1]:
        replies = random.randint(18, 75)
        retweets = random.randint(replies * 2, replies * 3)
        likes = random.randint(retweets * 5, retweets * 9)
        raw_lines.append(f"💬 {replies} 🔁 {retweets} ❤️ {likes}")

    header = raw_lines[0].strip()
    footer = raw_lines[-1].strip()

    body_lines: List[str] = []
    prev_blank = True
    for ln in raw_lines[1:-1]:
        stripped = ln.strip()
        if not stripped:
            if not prev_blank:
                body_lines.append("")
                prev_blank = True
        else:
            body_lines.append(stripped)
            prev_blank = False
    while body_lines and not body_lines[-1]:
        body_lines.pop()

    body = "\n".join(body_lines)
    return f"{header}\n\n{body}\n\n{footer}" if body else f"{header}\n\n{footer}"


def strip_tweet_chrome(text: str, max_chars: int = 380) -> str:
    """Extract compact post body (without X header/footer) for anti-repetition memory."""
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    if lines and ("@TheHaterCentral" in lines[0] or "@HaterCentral_" in lines[0]):
        lines = lines[1:]
    if lines and "💬" in lines[-1] and "❤️" in lines[-1]:
        lines = lines[:-1]
    body = " / ".join(lines)
    return (body[: max_chars - 3] + "...") if len(body) > max_chars else body
