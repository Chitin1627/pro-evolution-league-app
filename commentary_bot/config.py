"""Global environment configuration, IST timezone, indexed Gemini API key pool, and quiet hours."""

from dataclasses import dataclass, field
from datetime import timedelta, timezone, tzinfo
import os
from pathlib import Path
import re
from typing import Dict, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

_BOT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _BOT_DIR.parent
load_dotenv(_BOT_DIR / ".env")
load_dotenv(_REPO_ROOT / ".env")


def _load_ist() -> tzinfo:
    try:
        return ZoneInfo("Asia/Kolkata")
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=5, minutes=30))


def _clean_env(name: str, default: str = "") -> str:
    """Read env var and strip whitespace plus accidental surrounding quotes from PaaS UIs."""
    raw = os.getenv(name)
    val = (default if raw is None else raw).strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        val = val[1:-1].strip()
    return val


def _is_valid_key(val: str) -> bool:
    return bool(val and "replace-with" not in val.lower())


def _parse_indexed_api_keys() -> Dict[int, str]:
    """
    Collect numbered Gemini API keys into `{1: key1, 2: key2, ...}`.
    Supports:
    - `GEMINI_API_KEY_1` (or `GEMINI_API_KEY`, including comma-separated lists)
    - `GEMINI_API_KEY_2` (or legacy `GEMINI_FALLBACK_API_KEY`)
    - Any additional `GEMINI_API_KEY_<N>` (e.g. `GEMINI_API_KEY_3`, `GEMINI_API_KEY_4`)
    """
    keys: Dict[int, str] = {}

    # 1. Explicit numbered keys: GEMINI_API_KEY_1, GEMINI_API_KEY_2, GEMINI_API_KEY_3, ...
    key_pattern = re.compile(r"^GEMINI_API_KEY_(\d+)$")
    for env_name in sorted(os.environ.keys()):
        match = key_pattern.match(env_name)
        if not match:
            continue
        idx = int(match.group(1))
        val = _clean_env(env_name)
        if idx >= 1 and _is_valid_key(val):
            keys[idx] = val

    # 2. Primary unnumbered GEMINI_API_KEY -> fills slot #1 (and subsequent free slots if comma-separated)
    raw_primary = _clean_env("GEMINI_API_KEY")
    if raw_primary:
        parts = [p.strip().strip("'\"") for p in raw_primary.split(",") if _is_valid_key(p.strip().strip("'\""))]
        next_idx = 1
        for part in parts:
            if part in keys.values():
                continue
            while next_idx in keys:
                next_idx += 1
            keys[next_idx] = part
            next_idx += 1

    # 3. Legacy GEMINI_FALLBACK_API_KEY -> fills next available slot (usually #2)
    raw_legacy_fb = _clean_env("GEMINI_FALLBACK_API_KEY")
    if _is_valid_key(raw_legacy_fb) and raw_legacy_fb not in keys.values():
        next_idx = 2
        while next_idx in keys:
            next_idx += 1
        keys[next_idx] = raw_legacy_fb

    return dict(sorted(keys.items()))


def _parse_indexed_hf_tokens() -> Dict[int, str]:
    """
    Collect numbered Hugging Face tokens into `{1: tok1, 2: tok2, 3: tok3, ...}`.
    Supports:
    - `HF_TOKEN_1`, `HF_TOKEN_2`, `HF_TOKEN_3`, ...
    - `HF_TOKEN` (single token or comma-separated list)
    """
    tokens: Dict[int, str] = {}

    tok_pattern = re.compile(r"^HF_TOKEN_(\d+)$")
    for env_name in sorted(os.environ.keys()):
        match = tok_pattern.match(env_name)
        if not match:
            continue
        idx = int(match.group(1))
        val = _clean_env(env_name)
        if idx >= 1 and _is_valid_key(val):
            tokens[idx] = val

    raw_primary = _clean_env("HF_TOKEN")
    if raw_primary:
        parts = [p.strip().strip("'\"") for p in raw_primary.split(",") if _is_valid_key(p.strip().strip("'\""))]
        next_idx = 1
        for part in parts:
            if part in tokens.values():
                continue
            while next_idx in tokens:
                next_idx += 1
            tokens[next_idx] = part
            next_idx += 1

    return dict(sorted(tokens.items()))


def _normalize_postgres_url(url: str) -> str:
    """Normalize SQLAlchemy / Heroku Postgres schemes so raw libpq/psycopg connects cleanly."""
    if not url:
        return ""
    for prefix in ("postgresql+psycopg://", "postgresql+psycopg2://", "postgresql+asyncpg://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql://" + url[len(prefix) :]
    return url


IST: tzinfo = _load_ist()


@dataclass(frozen=True)
class QuietHoursConfig:
    """IST time window during which the bot will not post (e.g. 02:00 -> 08:00)."""

    enabled: bool
    start_hour_ist: int  # 0-23 inclusive
    end_hour_ist: int    # 0-23 exclusive (wraps past midnight if start > end)


@dataclass(frozen=True)
class Settings:
    """Global runtime & credential settings (per-feature schedules & models live in `features/<name>/pipeline.yaml`)."""

    telegram_bot_token: str
    telegram_chat_id: int
    league_database_url: str
    state_database_url: str
    gemini_api_keys: Dict[int, str]
    tweet_card_image_override: Optional[bool]
    trigger_on_boot: bool
    quiet_hours: QuietHoursConfig
    global_min_gap_minutes: int
    inactive_season_poll_hours: float
    hf_token: str = ""
    hf_tokens: Dict[int, str] = field(default_factory=dict)
    pundit_tts_space_url: str = "https://proudsoda-pundit-voice-studio.hf.space"

    @classmethod
    def from_env(cls) -> "Settings":
        chat_raw = _clean_env("TELEGRAM_CHAT_ID", "0")
        try:
            parsed_chat_id = int(chat_raw) if chat_raw else 0
        except ValueError:
            parsed_chat_id = 0

        quiet_hours = QuietHoursConfig(
            enabled=True,
            start_hour_ist=2,  # 02:00 AM IST
            end_hour_ist=8,    # 08:00 AM IST
        )

        # Optional .env override for Hater Central's tweet_card_image option (None = use pipeline.yaml)
        raw_tweet_override = os.getenv("TWEET_CARD_IMAGE")
        tweet_card_override: Optional[bool] = None
        if raw_tweet_override is not None and raw_tweet_override.strip():
            cleaned_flag = _clean_env("TWEET_CARD_IMAGE").lower()
            tweet_card_override = cleaned_flag not in ("0", "false", "no", "off")

        trigger_boot_raw = _clean_env("TRIGGER_ON_BOOT", "false").lower()
        trigger_on_boot = trigger_boot_raw in ("1", "true", "yes", "on")

        hf_tokens = _parse_indexed_hf_tokens()
        primary_hf_token = next(iter(hf_tokens.values()), "")
        return cls(
            telegram_bot_token=_clean_env("TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=parsed_chat_id,
            league_database_url=_normalize_postgres_url(_clean_env("LEAGUE_DATABASE_URL")),
            state_database_url=_normalize_postgres_url(_clean_env("STATE_DATABASE_URL")),
            gemini_api_keys=_parse_indexed_api_keys(),
            tweet_card_image_override=tweet_card_override,
            trigger_on_boot=trigger_on_boot,
            quiet_hours=quiet_hours,
            global_min_gap_minutes=60,
            inactive_season_poll_hours=12.0,
            hf_token=primary_hf_token,
            hf_tokens=hf_tokens,
            pundit_tts_space_url=_clean_env(
                "PUNDIT_TTS_SPACE_URL",
                "https://proudsoda-pundit-voice-studio.hf.space",
            ).rstrip("/"),
        )

    @property
    def has_state_db(self) -> bool:
        """True when Option B (Bot State NeonDB) is configured."""
        return bool(self.state_database_url)

    def validate_required(self, require_telegram: bool = True) -> None:
        """Validate required credentials (allow skipping Telegram for --dry-run)."""
        missing = []
        if not self.league_database_url:
            missing.append("LEAGUE_DATABASE_URL")
        if not self.gemini_api_keys:
            missing.append("GEMINI_API_KEY (or GEMINI_API_KEY_1)")
        if require_telegram:
            if not self.telegram_bot_token:
                missing.append("TELEGRAM_BOT_TOKEN")
            if not self.telegram_chat_id:
                missing.append("TELEGRAM_CHAT_ID")
        if missing:
            raise RuntimeError(
                f"Missing required environment variables: {', '.join(missing)}"
            )
