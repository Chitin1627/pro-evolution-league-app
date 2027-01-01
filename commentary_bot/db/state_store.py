"""StateStore interface: MemoryStateStore (RAM fallback) and PostgresStateStore (per-feature NeonDB tables)."""

import asyncio
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import json
import logging
import re
from typing import Any, Awaitable, Callable, Deque, Dict, List, Optional, Protocol, Sequence, Tuple, TypeVar

import psycopg
from psycopg.types.json import Jsonb

logger = logging.getLogger(__name__)

T = TypeVar("T")

STATE_DB_CONNECT_TIMEOUT_SEC = 15
STATE_DB_QUERY_TIMEOUT_SEC = 20.0
STATE_DB_MAX_RETRIES = 3

FEATURE_TABLES: Dict[str, str] = {
    "hater_central": "hater_central_posts",
    "pundits": "pundits_posts",
}

HATER_CENTRAL_POSTS_DDL = """
CREATE TABLE IF NOT EXISTS hater_central_posts (
    id                  BIGSERIAL PRIMARY KEY,
    season_key          TEXT NOT NULL,
    matchweek           INTEGER NOT NULL,
    message_text        TEXT NOT NULL,
    scratchpad          TEXT,
    primary_targets     TEXT[] NOT NULL DEFAULT '{}',
    focal_targets       TEXT[] NOT NULL DEFAULT '{}',
    slander_names       JSONB NOT NULL DEFAULT '{}'::jsonb,
    angle               TEXT NOT NULL,
    format_style        TEXT NOT NULL,
    tools_used          TEXT[] NOT NULL DEFAULT '{}',
    writer_model        TEXT,
    delivery_mode       TEXT NOT NULL DEFAULT 'photo',
    telegram_message_id BIGINT,
    posted_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_hc_posts_season_posted
    ON hater_central_posts (season_key, posted_at DESC);
"""

PUNDITS_POSTS_DDL = """
CREATE TABLE IF NOT EXISTS pundits_posts (
    id                  BIGSERIAL PRIMARY KEY,
    season_key          TEXT NOT NULL,
    matchweek           INTEGER NOT NULL,
    message_text        TEXT NOT NULL,
    scratchpad          TEXT,
    primary_targets     TEXT[] NOT NULL DEFAULT '{}',
    focal_targets       TEXT[] NOT NULL DEFAULT '{}',
    slander_names       JSONB NOT NULL DEFAULT '{}'::jsonb,
    angle               TEXT NOT NULL,
    format_style        TEXT NOT NULL,
    tools_used          TEXT[] NOT NULL DEFAULT '{}',
    writer_model        TEXT,
    delivery_mode       TEXT NOT NULL DEFAULT 'audio',
    telegram_message_id BIGINT,
    posted_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_pundits_posts_season_posted
    ON pundits_posts (season_key, posted_at DESC);
"""

PLAYER_INTERVIEWS_DDL = """
CREATE TABLE IF NOT EXISTS player_interviews (
    id                          BIGSERIAL PRIMARY KEY,
    season_id                   INTEGER NOT NULL,
    season_key                  TEXT NOT NULL DEFAULT '',
    match_id                    INTEGER NOT NULL,
    matchweek                   INTEGER NOT NULL,
    question_index              SMALLINT NOT NULL,
    role_slot                   TEXT NOT NULL,
    home_team_id                INTEGER NOT NULL,
    home_team_name              TEXT NOT NULL,
    away_team_id                INTEGER NOT NULL,
    away_team_name              TEXT NOT NULL,
    home_score                  INTEGER NOT NULL,
    away_score                  INTEGER NOT NULL,
    target_app_user_id          INTEGER NOT NULL,
    target_player_name          TEXT NOT NULL,
    target_team_id              INTEGER NOT NULL,
    target_team_name            TEXT NOT NULL,
    target_telegram_user_id     BIGINT,
    target_telegram_username    TEXT,
    question_text               TEXT NOT NULL,
    question_angle              TEXT NOT NULL DEFAULT '',
    context_summary             JSONB NOT NULL DEFAULT '{}'::jsonb,
    generator_model             TEXT,
    telegram_chat_id            BIGINT,
    telegram_message_id         BIGINT UNIQUE,
    status                      TEXT NOT NULL DEFAULT 'awaiting_reply',
    reply_message_id            BIGINT,
    responder_telegram_user_id  BIGINT,
    responder_telegram_username TEXT,
    audio_file_id               TEXT,
    audio_mime_type             TEXT,
    audio_duration_sec          INTEGER,
    transcript_original         TEXT,
    transcript_english          TEXT,
    transcription_model         TEXT,
    translation_model           TEXT,
    asked_at                    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    answered_at                 TIMESTAMPTZ,
    hater_central_used_at       TIMESTAMPTZ,
    pundits_used_at             TIMESTAMPTZ,
    UNIQUE (season_id, match_id, question_index)
);

ALTER TABLE player_interviews
    ADD COLUMN IF NOT EXISTS hater_central_used_at TIMESTAMPTZ;
ALTER TABLE player_interviews
    ADD COLUMN IF NOT EXISTS pundits_used_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_player_interviews_msg
    ON player_interviews (telegram_message_id)
    WHERE telegram_message_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_player_interviews_match
    ON player_interviews (season_id, match_id);

CREATE INDEX IF NOT EXISTS idx_player_interviews_status
    ON player_interviews (status, asked_at DESC);
"""


def _redact_db_error(exc: Exception) -> str:
    return re.sub(r"://([^:/@\s]+):([^@\s]+)@", r"://\1:<REDACTED>@", str(exc))


@dataclass(frozen=True)
class PostRecord:
    """Metadata and content for a generated post, persisted to per-feature DB tables or RAM."""

    branch: str
    focal_targets: Tuple[str, ...]
    angle: str
    message_text: str
    season_key: str
    format_style: str = ""
    primary_targets: Tuple[str, ...] = ()
    slander_names: Dict[str, str] = field(default_factory=dict)
    matchweek: int = 0
    scratchpad: str = ""
    tools_used: Tuple[str, ...] = ()
    writer_model: str = ""
    delivery_mode: str = "photo"
    telegram_message_id: Optional[int] = None
    posted_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass(frozen=True)
class InterviewRecord:
    """One dynamically generated post-match interview question and its voice-note reply."""

    season_id: int
    match_id: int
    matchweek: int
    question_index: int
    role_slot: str
    home_team_id: int
    home_team_name: str
    away_team_id: int
    away_team_name: str
    home_score: int
    away_score: int
    target_app_user_id: int
    target_player_name: str
    target_team_id: int
    target_team_name: str
    question_text: str
    season_key: str = ""
    target_telegram_user_id: Optional[int] = None
    target_telegram_username: Optional[str] = None
    question_angle: str = ""
    context_summary: Dict[str, Any] = field(default_factory=dict)
    generator_model: Optional[str] = None
    telegram_chat_id: Optional[int] = None
    telegram_message_id: Optional[int] = None
    status: str = "awaiting_reply"
    reply_message_id: Optional[int] = None
    responder_telegram_user_id: Optional[int] = None
    responder_telegram_username: Optional[str] = None
    audio_file_id: Optional[str] = None
    audio_mime_type: Optional[str] = None
    audio_duration_sec: Optional[int] = None
    transcript_original: Optional[str] = None
    transcript_english: Optional[str] = None
    transcription_model: Optional[str] = None
    translation_model: Optional[str] = None
    asked_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    answered_at: Optional[datetime] = None
    hater_central_used_at: Optional[datetime] = None
    pundits_used_at: Optional[datetime] = None
    id: Optional[int] = None


class StateStore(Protocol):
    """Persistence contract shared by MemoryStateStore (RAM) and PostgresStateStore (NeonDB #2)."""

    async def ensure_schema(self) -> None:
        """Create per-feature tables & indexes if they do not exist."""
        ...

    async def get_recent_posts(
        self,
        branch: Optional[str] = None,
        limit: int = 10,
        *,
        season_key: Optional[str] = None,
    ) -> List[PostRecord]:
        """Return most recent posts (newest first), optionally filtered by feature and season_key."""
        ...

    async def record_post(self, record: PostRecord) -> None:
        """Persist a newly generated/delivered post."""
        ...

    async def get_recent_exclusions(
        self,
        branch: str,
        n_targets: int = 2,
        n_angles: int = 2,
        *,
        season_key: Optional[str] = None,
    ) -> Tuple[List[str], List[str]]:
        """Return recent cooldown targets (from `primary_targets`) and `angle`s to avoid."""
        ...

    async def get_last_format(
        self,
        branch: str,
        *,
        season_key: Optional[str] = None,
    ) -> Optional[str]:
        """Return the format_style used by the most recent post in `branch`."""
        ...

    async def get_recent_slander_names(
        self,
        branch: str,
        limit: int = 10,
        *,
        season_key: Optional[str] = None,
    ) -> Dict[str, str]:
        """Return recent `{real_name: slander_nickname}` pairs for anti-repetition / callback memory."""
        ...

    async def get_target_last_posted(
        self,
        branch: str,
        *,
        season_key: Optional[str] = None,
    ) -> Dict[str, datetime]:
        """Return `{canonical_target_lower: latest_posted_at}` for least-recently-roasted fallback."""
        ...

    async def has_interviews_for_match(self, season_id: int, match_id: int) -> bool:
        """Return True if interview questions already exist for `(season_id, match_id)`."""
        ...

    async def save_interview_questions(
        self,
        records: Sequence[InterviewRecord],
    ) -> List[InterviewRecord]:
        """Persist generated interview question rows and return inserted rows with IDs."""
        ...

    async def get_interview_by_message_id(
        self,
        telegram_message_id: int,
    ) -> Optional[InterviewRecord]:
        """Look up an interview question row by its Telegram message ID."""
        ...

    async def record_interview_answer(
        self,
        interview_id: int,
        *,
        reply_message_id: int,
        responder_telegram_user_id: int,
        responder_telegram_username: Optional[str],
        audio_file_id: str,
        audio_mime_type: str,
        audio_duration_sec: int,
        transcript_original: str,
        transcript_english: str,
        transcription_model: str,
        translation_model: str,
    ) -> bool:
        """Atomically transition an `awaiting_reply` interview row to `answered`."""
        ...

    async def get_recent_answered_interviews(
        self,
        *,
        season_id: Optional[int] = None,
        limit: int = 10,
        unused_by_hater_central_only: bool = False,
        unused_by_pundits_only: bool = False,
    ) -> List[InterviewRecord]:
        """Return recently answered interviews (newest first)."""
        ...

    async def mark_interviews_used_by_hater_central(
        self,
        interview_ids: Sequence[int],
    ) -> None:
        """Mark the given interview row IDs as roasted by Hater Central."""
        ...

    async def mark_interviews_used_by_pundits(
        self,
        interview_ids: Sequence[int],
    ) -> None:
        """Mark the given interview row IDs as referenced by Pundits."""
        ...


class MemoryStateStore:
    """
    Zero-DB in-memory ring buffer fallback for anti-repetition cooldowns when STATE_DATABASE_URL is blank.
    """

    def __init__(self, maxlen: int = 50) -> None:
        self._default_maxlen = max(1, int(maxlen))
        self._posts_by_branch: Dict[str, Deque[PostRecord]] = {}
        self._limits_by_branch: Dict[str, int] = {}
        self._store_text_by_branch: Dict[str, bool] = {}
        self._interviews: List[InterviewRecord] = []
        self._next_interview_id: int = 1

    async def ensure_schema(self) -> None:
        return None

    def configure_feature(
        self,
        branch: str,
        *,
        max_stored_posts: int = 50,
        store_message_text: bool = True,
    ) -> None:
        """Set per-feature ring-buffer size and whether full `message_text` is retained."""
        limit = max(1, int(max_stored_posts))
        self._limits_by_branch[branch] = limit
        self._store_text_by_branch[branch] = bool(store_message_text)
        if branch in self._posts_by_branch:
            existing = list(self._posts_by_branch[branch])[-limit:]
            self._posts_by_branch[branch] = deque(existing, maxlen=limit)

    def _bucket_for(self, branch: str) -> Deque[PostRecord]:
        if branch not in self._posts_by_branch:
            limit = self._limits_by_branch.get(branch, self._default_maxlen)
            self._posts_by_branch[branch] = deque(maxlen=limit)
        return self._posts_by_branch[branch]

    async def get_recent_posts(
        self,
        branch: Optional[str] = None,
        limit: int = 10,
        *,
        season_key: Optional[str] = None,
    ) -> List[PostRecord]:
        if branch is not None:
            items = list(self._posts_by_branch.get(branch, ()))
        else:
            items = [p for bucket in self._posts_by_branch.values() for p in bucket]
            items.sort(key=lambda p: p.posted_at)
        if season_key is not None:
            items = [p for p in items if p.season_key == season_key]
        items.reverse()
        return items[:limit]

    async def record_post(self, record: PostRecord) -> None:
        store_text = self._store_text_by_branch.get(record.branch, True)
        to_store = record if store_text else replace(record, message_text="")
        self._bucket_for(record.branch).append(to_store)

    async def get_recent_exclusions(
        self,
        branch: str,
        n_targets: int = 2,
        n_angles: int = 2,
        *,
        season_key: Optional[str] = None,
    ) -> Tuple[List[str], List[str]]:
        recent = await self.get_recent_posts(
            branch=branch,
            limit=max(n_targets, n_angles, 1),
            season_key=season_key,
        )
        targets: List[str] = []
        angles: List[str] = []

        for post in recent[:n_targets]:
            cooldown_targets = post.primary_targets or post.focal_targets
            for t in cooldown_targets:
                if t and t not in targets:
                    targets.append(t)

        for post in recent[:n_angles]:
            if post.angle and post.angle not in angles:
                angles.append(post.angle)

        return targets, angles

    async def get_last_format(
        self,
        branch: str,
        *,
        season_key: Optional[str] = None,
    ) -> Optional[str]:
        recent = await self.get_recent_posts(branch=branch, limit=1, season_key=season_key)
        if recent and recent[0].format_style:
            return recent[0].format_style
        return None

    async def get_recent_slander_names(
        self,
        branch: str,
        limit: int = 10,
        *,
        season_key: Optional[str] = None,
    ) -> Dict[str, str]:
        recent = await self.get_recent_posts(branch=branch, limit=max(1, limit), season_key=season_key)
        merged: Dict[str, str] = {}
        # Iterate oldest-to-newest so latest nickname per entity wins if repeated
        for post in reversed(recent):
            for real_name, nick in (post.slander_names or {}).items():
                rn = str(real_name).strip()
                nk = str(nick).strip()
                if rn and nk:
                    merged[rn] = nk
        return merged

    async def get_target_last_posted(
        self,
        branch: str,
        *,
        season_key: Optional[str] = None,
    ) -> Dict[str, datetime]:
        recent = await self.get_recent_posts(branch=branch, limit=200, season_key=season_key)
        last_seen: Dict[str, datetime] = {}
        for post in recent:
            cooldown_targets = post.primary_targets or post.focal_targets
            for t in cooldown_targets:
                key = str(t or "").strip().lower()
                if key and key not in last_seen:
                    last_seen[key] = post.posted_at
        return last_seen

    async def has_interviews_for_match(self, season_id: int, match_id: int) -> bool:
        return any(
            r.season_id == int(season_id) and r.match_id == int(match_id)
            for r in self._interviews
        )

    async def save_interview_questions(
        self,
        records: Sequence[InterviewRecord],
    ) -> List[InterviewRecord]:
        existing_keys = {
            (r.season_id, r.match_id, r.question_index) for r in self._interviews
        }
        inserted: List[InterviewRecord] = []
        for rec in records:
            key = (rec.season_id, rec.match_id, rec.question_index)
            if key in existing_keys:
                continue
            saved = replace(rec, id=self._next_interview_id)
            self._next_interview_id += 1
            self._interviews.append(saved)
            existing_keys.add(key)
            inserted.append(saved)
        return inserted

    async def get_interview_by_message_id(
        self,
        telegram_message_id: int,
    ) -> Optional[InterviewRecord]:
        target_mid = int(telegram_message_id)
        for rec in self._interviews:
            if rec.telegram_message_id is not None and int(rec.telegram_message_id) == target_mid:
                return rec
        return None

    async def record_interview_answer(
        self,
        interview_id: int,
        *,
        reply_message_id: int,
        responder_telegram_user_id: int,
        responder_telegram_username: Optional[str],
        audio_file_id: str,
        audio_mime_type: str,
        audio_duration_sec: int,
        transcript_original: str,
        transcript_english: str,
        transcription_model: str,
        translation_model: str,
    ) -> bool:
        for idx, rec in enumerate(self._interviews):
            if rec.id == int(interview_id) and rec.status == "awaiting_reply":
                self._interviews[idx] = replace(
                    rec,
                    status="answered",
                    reply_message_id=int(reply_message_id),
                    responder_telegram_user_id=int(responder_telegram_user_id),
                    responder_telegram_username=responder_telegram_username,
                    audio_file_id=audio_file_id,
                    audio_mime_type=audio_mime_type,
                    audio_duration_sec=int(audio_duration_sec),
                    transcript_original=transcript_original,
                    transcript_english=transcript_english,
                    transcription_model=transcription_model,
                    translation_model=translation_model,
                    answered_at=datetime.now(timezone.utc),
                )
                return True
        return False

    async def get_recent_answered_interviews(
        self,
        *,
        season_id: Optional[int] = None,
        limit: int = 10,
        unused_by_hater_central_only: bool = False,
        unused_by_pundits_only: bool = False,
    ) -> List[InterviewRecord]:
        items = [r for r in self._interviews if r.status == "answered"]
        if season_id is not None:
            items = [r for r in items if r.season_id == int(season_id)]
        if unused_by_hater_central_only:
            items = [r for r in items if r.hater_central_used_at is None]
        if unused_by_pundits_only:
            items = [r for r in items if r.pundits_used_at is None]
        items.sort(
            key=lambda r: (r.answered_at or r.asked_at, r.id or 0),
            reverse=True,
        )
        return items[: max(1, int(limit))]

    async def mark_interviews_used_by_hater_central(
        self,
        interview_ids: Sequence[int],
    ) -> None:
        id_set = {int(i) for i in interview_ids if i is not None}
        if not id_set:
            return
        now = datetime.now(timezone.utc)
        for idx, rec in enumerate(self._interviews):
            if rec.id in id_set and rec.hater_central_used_at is None:
                self._interviews[idx] = replace(rec, hater_central_used_at=now)

    async def mark_interviews_used_by_pundits(
        self,
        interview_ids: Sequence[int],
    ) -> None:
        id_set = {int(i) for i in interview_ids if i is not None}
        if not id_set:
            return
        now = datetime.now(timezone.utc)
        for idx, rec in enumerate(self._interviews):
            if rec.id in id_set and rec.pundits_used_at is None:
                self._interviews[idx] = replace(rec, pundits_used_at=now)


class PostgresStateStore:
    """
    Persistent NeonDB #2 store using per-feature tables (Phase 1: `hater_central_posts`).
    Opens short-lived connections per operation so NeonDB scales to zero while sleeping.
    """

    def __init__(self, state_database_url: str) -> None:
        self._database_url = state_database_url
        self._schema_ready = False
        self._store_text_by_branch: Dict[str, bool] = {}

    def configure_feature(
        self,
        branch: str,
        *,
        max_stored_posts: int = 50,
        store_message_text: bool = True,
    ) -> None:
        """Retain interface parity with MemoryStateStore (Postgres keeps all history; honors `store_message_text`)."""
        _ = max_stored_posts
        self._store_text_by_branch[branch] = bool(store_message_text)

    async def _run_with_retries(
        self,
        op_name: str,
        fn: Callable[[psycopg.AsyncConnection[Any]], Awaitable[T]],
    ) -> T:
        last_exc: Optional[Exception] = None
        for attempt in range(1, STATE_DB_MAX_RETRIES + 1):
            try:
                async with await psycopg.AsyncConnection.connect(
                    conninfo=self._database_url,
                    connect_timeout=STATE_DB_CONNECT_TIMEOUT_SEC,
                ) as conn:
                    return await asyncio.wait_for(fn(conn), timeout=STATE_DB_QUERY_TIMEOUT_SEC)
            except (psycopg.OperationalError, psycopg.InterfaceError, OSError, asyncio.TimeoutError) as exc:
                last_exc = exc
                if attempt < STATE_DB_MAX_RETRIES:
                    backoff = 1.5 * (2 ** (attempt - 1))
                    logger.warning(
                        "StateDB '%s' attempt %d/%d failed (%s); retrying in %.1fs...",
                        op_name,
                        attempt,
                        STATE_DB_MAX_RETRIES,
                        type(exc).__name__,
                        backoff,
                    )
                    await asyncio.sleep(backoff)
                else:
                    logger.error("StateDB '%s' failed after %d attempts.", op_name, STATE_DB_MAX_RETRIES)

        assert last_exc is not None
        raise RuntimeError(
            f"StateDB '{op_name}' failed after {STATE_DB_MAX_RETRIES} retries "
            f"({type(last_exc).__name__}): {_redact_db_error(last_exc)}"
        ) from None

    async def ensure_schema(self) -> None:
        if self._schema_ready:
            return

        async def _init(conn: psycopg.AsyncConnection[Any]) -> None:
            async with conn.cursor() as cur:
                await cur.execute(HATER_CENTRAL_POSTS_DDL)
                await cur.execute(PUNDITS_POSTS_DDL)
                await cur.execute(PLAYER_INTERVIEWS_DDL)
            await conn.commit()

        await self._run_with_retries("ensure_schema", _init)
        self._schema_ready = True
        logger.info(
            "StateDB schema verified (tables: %s, player_interviews).",
            ", ".join(FEATURE_TABLES.values()),
        )

    @staticmethod
    def _table_for(branch: Optional[str]) -> str:
        name = branch or "hater_central"
        if name not in FEATURE_TABLES:
            raise NotImplementedError(
                f"No Postgres state table defined yet for feature '{name}'. Known: {list(FEATURE_TABLES)}"
            )
        return FEATURE_TABLES[name]

    @staticmethod
    def _row_to_record(branch: str, row: Tuple[Any, ...]) -> PostRecord:
        (
            season_key,
            matchweek,
            message_text,
            scratchpad,
            primary_targets,
            focal_targets,
            slander_names,
            angle,
            format_style,
            tools_used,
            writer_model,
            delivery_mode,
            telegram_message_id,
            posted_at,
        ) = row
        parsed_slander: Dict[str, str] = {}
        if isinstance(slander_names, dict):
            parsed_slander = {str(k): str(v) for k, v in slander_names.items() if k and v}
        elif isinstance(slander_names, str) and slander_names.strip():
            try:
                loaded = json.loads(slander_names)
                if isinstance(loaded, dict):
                    parsed_slander = {str(k): str(v) for k, v in loaded.items() if k and v}
            except Exception:
                pass

        return PostRecord(
            branch=branch,
            season_key=str(season_key or ""),
            matchweek=int(matchweek or 0),
            message_text=str(message_text or ""),
            scratchpad=str(scratchpad or ""),
            primary_targets=tuple(str(t) for t in (primary_targets or ())),
            focal_targets=tuple(str(t) for t in (focal_targets or ())),
            slander_names=parsed_slander,
            angle=str(angle or ""),
            format_style=str(format_style or ""),
            tools_used=tuple(str(t) for t in (tools_used or ())),
            writer_model=str(writer_model or ""),
            delivery_mode=str(delivery_mode or "photo"),
            telegram_message_id=int(telegram_message_id) if telegram_message_id is not None else None,
            posted_at=posted_at if isinstance(posted_at, datetime) else datetime.now(timezone.utc),
        )

    async def get_recent_posts(
        self,
        branch: Optional[str] = None,
        limit: int = 10,
        *,
        season_key: Optional[str] = None,
    ) -> List[PostRecord]:
        await self.ensure_schema()
        resolved_branch = branch or "hater_central"
        table = self._table_for(resolved_branch)
        safe_limit = max(1, int(limit))

        async def _query(conn: psycopg.AsyncConnection[Any]) -> List[PostRecord]:
            async with conn.cursor() as cur:
                if season_key is not None:
                    await cur.execute(
                        f"""
                        SELECT season_key, matchweek, message_text, scratchpad,
                               primary_targets, focal_targets, slander_names,
                               angle, format_style, tools_used, writer_model,
                               delivery_mode, telegram_message_id, posted_at
                        FROM {table}
                        WHERE season_key = %s
                        ORDER BY posted_at DESC, id DESC
                        LIMIT %s
                        """,
                        (season_key, safe_limit),
                    )
                else:
                    await cur.execute(
                        f"""
                        SELECT season_key, matchweek, message_text, scratchpad,
                               primary_targets, focal_targets, slander_names,
                               angle, format_style, tools_used, writer_model,
                               delivery_mode, telegram_message_id, posted_at
                        FROM {table}
                        ORDER BY posted_at DESC, id DESC
                        LIMIT %s
                        """,
                        (safe_limit,),
                    )
                rows = await cur.fetchall()
            return [self._row_to_record(resolved_branch, r) for r in rows]

        return await self._run_with_retries(f"get_recent_posts({resolved_branch})", _query)

    async def record_post(self, record: PostRecord) -> None:
        await self.ensure_schema()
        table = self._table_for(record.branch)
        store_text = self._store_text_by_branch.get(record.branch, True)
        msg_text = record.message_text if store_text else ""

        async def _insert(conn: psycopg.AsyncConnection[Any]) -> None:
            async with conn.cursor() as cur:
                await cur.execute(
                    f"""
                    INSERT INTO {table} (
                        season_key, matchweek, message_text, scratchpad,
                        primary_targets, focal_targets, slander_names,
                        angle, format_style, tools_used, writer_model,
                        delivery_mode, telegram_message_id, posted_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        record.season_key,
                        int(record.matchweek),
                        msg_text,
                        record.scratchpad or None,
                        list(record.primary_targets),
                        list(record.focal_targets),
                        Jsonb(dict(record.slander_names or {})),
                        record.angle,
                        record.format_style,
                        list(record.tools_used),
                        record.writer_model or None,
                        record.delivery_mode or "photo",
                        record.telegram_message_id,
                        record.posted_at,
                    ),
                )
            await conn.commit()

        await self._run_with_retries(f"record_post({record.branch})", _insert)

    async def get_recent_exclusions(
        self,
        branch: str,
        n_targets: int = 2,
        n_angles: int = 2,
        *,
        season_key: Optional[str] = None,
    ) -> Tuple[List[str], List[str]]:
        recent = await self.get_recent_posts(
            branch=branch,
            limit=max(n_targets, n_angles, 1),
            season_key=season_key,
        )
        targets: List[str] = []
        angles: List[str] = []

        for post in recent[:n_targets]:
            cooldown_targets = post.primary_targets or post.focal_targets
            for t in cooldown_targets:
                if t and t not in targets:
                    targets.append(t)

        for post in recent[:n_angles]:
            if post.angle and post.angle not in angles:
                angles.append(post.angle)

        return targets, angles

    async def get_last_format(
        self,
        branch: str,
        *,
        season_key: Optional[str] = None,
    ) -> Optional[str]:
        recent = await self.get_recent_posts(branch=branch, limit=1, season_key=season_key)
        if recent and recent[0].format_style:
            return recent[0].format_style
        return None

    async def get_recent_slander_names(
        self,
        branch: str,
        limit: int = 10,
        *,
        season_key: Optional[str] = None,
    ) -> Dict[str, str]:
        recent = await self.get_recent_posts(branch=branch, limit=max(1, limit), season_key=season_key)
        merged: Dict[str, str] = {}
        for post in reversed(recent):
            for real_name, nick in (post.slander_names or {}).items():
                rn = str(real_name).strip()
                nk = str(nick).strip()
                if rn and nk:
                    merged[rn] = nk
        return merged

    async def get_target_last_posted(
        self,
        branch: str,
        *,
        season_key: Optional[str] = None,
    ) -> Dict[str, datetime]:
        recent = await self.get_recent_posts(branch=branch, limit=200, season_key=season_key)
        last_seen: Dict[str, datetime] = {}
        for post in recent:
            cooldown_targets = post.primary_targets or post.focal_targets
            for t in cooldown_targets:
                key = str(t or "").strip().lower()
                if key and key not in last_seen:
                    last_seen[key] = post.posted_at
        return last_seen

    @staticmethod
    def _row_to_interview(row: Tuple[Any, ...]) -> InterviewRecord:
        (
            rec_id,
            season_id,
            season_key,
            match_id,
            matchweek,
            question_index,
            role_slot,
            home_team_id,
            home_team_name,
            away_team_id,
            away_team_name,
            home_score,
            away_score,
            target_app_user_id,
            target_player_name,
            target_team_id,
            target_team_name,
            target_telegram_user_id,
            target_telegram_username,
            question_text,
            question_angle,
            context_summary,
            generator_model,
            telegram_chat_id,
            telegram_message_id,
            status,
            reply_message_id,
            responder_telegram_user_id,
            responder_telegram_username,
            audio_file_id,
            audio_mime_type,
            audio_duration_sec,
            transcript_original,
            transcript_english,
            transcription_model,
            translation_model,
            asked_at,
            answered_at,
            hater_central_used_at,
            pundits_used_at,
        ) = row

        parsed_ctx: Dict[str, Any] = {}
        if isinstance(context_summary, dict):
            parsed_ctx = dict(context_summary)
        elif isinstance(context_summary, str) and context_summary.strip():
            try:
                loaded = json.loads(context_summary)
                if isinstance(loaded, dict):
                    parsed_ctx = loaded
            except Exception:
                pass

        return InterviewRecord(
            id=int(rec_id),
            season_id=int(season_id),
            season_key=str(season_key or ""),
            match_id=int(match_id),
            matchweek=int(matchweek),
            question_index=int(question_index),
            role_slot=str(role_slot or ""),
            home_team_id=int(home_team_id),
            home_team_name=str(home_team_name or ""),
            away_team_id=int(away_team_id),
            away_team_name=str(away_team_name or ""),
            home_score=int(home_score),
            away_score=int(away_score),
            target_app_user_id=int(target_app_user_id),
            target_player_name=str(target_player_name or ""),
            target_team_id=int(target_team_id),
            target_team_name=str(target_team_name or ""),
            target_telegram_user_id=int(target_telegram_user_id) if target_telegram_user_id is not None else None,
            target_telegram_username=str(target_telegram_username) if target_telegram_username is not None else None,
            question_text=str(question_text or ""),
            question_angle=str(question_angle or ""),
            context_summary=parsed_ctx,
            generator_model=str(generator_model) if generator_model is not None else None,
            telegram_chat_id=int(telegram_chat_id) if telegram_chat_id is not None else None,
            telegram_message_id=int(telegram_message_id) if telegram_message_id is not None else None,
            status=str(status or "awaiting_reply"),
            reply_message_id=int(reply_message_id) if reply_message_id is not None else None,
            responder_telegram_user_id=(
                int(responder_telegram_user_id) if responder_telegram_user_id is not None else None
            ),
            responder_telegram_username=(
                str(responder_telegram_username) if responder_telegram_username is not None else None
            ),
            audio_file_id=str(audio_file_id) if audio_file_id is not None else None,
            audio_mime_type=str(audio_mime_type) if audio_mime_type is not None else None,
            audio_duration_sec=int(audio_duration_sec) if audio_duration_sec is not None else None,
            transcript_original=str(transcript_original) if transcript_original is not None else None,
            transcript_english=str(transcript_english) if transcript_english is not None else None,
            transcription_model=str(transcription_model) if transcription_model is not None else None,
            translation_model=str(translation_model) if translation_model is not None else None,
            asked_at=asked_at if isinstance(asked_at, datetime) else datetime.now(timezone.utc),
            answered_at=answered_at if isinstance(answered_at, datetime) else None,
            hater_central_used_at=(
                hater_central_used_at if isinstance(hater_central_used_at, datetime) else None
            ),
            pundits_used_at=(
                pundits_used_at if isinstance(pundits_used_at, datetime) else None
            ),
        )

    _INTERVIEW_SELECT_COLS = """
        id, season_id, season_key, match_id, matchweek, question_index, role_slot,
        home_team_id, home_team_name, away_team_id, away_team_name,
        home_score, away_score, target_app_user_id, target_player_name,
        target_team_id, target_team_name, target_telegram_user_id,
        target_telegram_username, question_text, question_angle,
        context_summary, generator_model, telegram_chat_id, telegram_message_id,
        status, reply_message_id, responder_telegram_user_id,
        responder_telegram_username, audio_file_id, audio_mime_type,
        audio_duration_sec, transcript_original, transcript_english,
        transcription_model, translation_model, asked_at, answered_at,
        hater_central_used_at, pundits_used_at
    """

    async def has_interviews_for_match(self, season_id: int, match_id: int) -> bool:
        await self.ensure_schema()

        async def _exists(conn: psycopg.AsyncConnection[Any]) -> bool:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT 1
                    FROM player_interviews
                    WHERE season_id = %s AND match_id = %s
                    LIMIT 1
                    """,
                    (int(season_id), int(match_id)),
                )
                return (await cur.fetchone()) is not None

        return await self._run_with_retries("has_interviews_for_match", _exists)

    async def save_interview_questions(
        self,
        records: Sequence[InterviewRecord],
    ) -> List[InterviewRecord]:
        if not records:
            return []
        await self.ensure_schema()

        async def _insert(conn: psycopg.AsyncConnection[Any]) -> List[InterviewRecord]:
            inserted: List[InterviewRecord] = []
            async with conn.cursor() as cur:
                for rec in records:
                    await cur.execute(
                        """
                        INSERT INTO player_interviews (
                            season_id, season_key, match_id, matchweek, question_index, role_slot,
                            home_team_id, home_team_name, away_team_id, away_team_name,
                            home_score, away_score, target_app_user_id, target_player_name,
                            target_team_id, target_team_name, target_telegram_user_id,
                            target_telegram_username, question_text, question_angle,
                            context_summary, generator_model, telegram_chat_id,
                            telegram_message_id, status, asked_at
                        )
                        VALUES (
                            %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s,
                            %s, %s, %s, %s,
                            %s, %s, %s,
                            %s, %s, %s,
                            %s, %s, %s,
                            %s, %s, %s
                        )
                        ON CONFLICT (season_id, match_id, question_index) DO NOTHING
                        RETURNING id
                        """,
                        (
                            int(rec.season_id),
                            rec.season_key,
                            int(rec.match_id),
                            int(rec.matchweek),
                            int(rec.question_index),
                            rec.role_slot,
                            int(rec.home_team_id),
                            rec.home_team_name,
                            int(rec.away_team_id),
                            rec.away_team_name,
                            int(rec.home_score),
                            int(rec.away_score),
                            int(rec.target_app_user_id),
                            rec.target_player_name,
                            int(rec.target_team_id),
                            rec.target_team_name,
                            int(rec.target_telegram_user_id) if rec.target_telegram_user_id is not None else None,
                            rec.target_telegram_username,
                            rec.question_text,
                            rec.question_angle,
                            Jsonb(dict(rec.context_summary or {})),
                            rec.generator_model,
                            int(rec.telegram_chat_id) if rec.telegram_chat_id is not None else None,
                            int(rec.telegram_message_id) if rec.telegram_message_id is not None else None,
                            rec.status or "awaiting_reply",
                            rec.asked_at,
                        ),
                    )
                    row = await cur.fetchone()
                    if row is not None:
                        inserted.append(replace(rec, id=int(row[0])))
            await conn.commit()
            return inserted

        return await self._run_with_retries("save_interview_questions", _insert)

    async def get_interview_by_message_id(
        self,
        telegram_message_id: int,
    ) -> Optional[InterviewRecord]:
        await self.ensure_schema()

        async def _query(conn: psycopg.AsyncConnection[Any]) -> Optional[InterviewRecord]:
            async with conn.cursor() as cur:
                await cur.execute(
                    f"""
                    SELECT {self._INTERVIEW_SELECT_COLS}
                    FROM player_interviews
                    WHERE telegram_message_id = %s
                    LIMIT 1
                    """,
                    (int(telegram_message_id),),
                )
                row = await cur.fetchone()
            return self._row_to_interview(row) if row is not None else None

        return await self._run_with_retries("get_interview_by_message_id", _query)

    async def record_interview_answer(
        self,
        interview_id: int,
        *,
        reply_message_id: int,
        responder_telegram_user_id: int,
        responder_telegram_username: Optional[str],
        audio_file_id: str,
        audio_mime_type: str,
        audio_duration_sec: int,
        transcript_original: str,
        transcript_english: str,
        transcription_model: str,
        translation_model: str,
    ) -> bool:
        await self.ensure_schema()

        async def _update(conn: psycopg.AsyncConnection[Any]) -> bool:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE player_interviews
                    SET status = 'answered',
                        reply_message_id = %s,
                        responder_telegram_user_id = %s,
                        responder_telegram_username = %s,
                        audio_file_id = %s,
                        audio_mime_type = %s,
                        audio_duration_sec = %s,
                        transcript_original = %s,
                        transcript_english = %s,
                        transcription_model = %s,
                        translation_model = %s,
                        answered_at = NOW()
                    WHERE id = %s AND status = 'awaiting_reply'
                    RETURNING id
                    """,
                    (
                        int(reply_message_id),
                        int(responder_telegram_user_id),
                        responder_telegram_username,
                        audio_file_id,
                        audio_mime_type,
                        int(audio_duration_sec),
                        transcript_original,
                        transcript_english,
                        transcription_model,
                        translation_model,
                        int(interview_id),
                    ),
                )
                row = await cur.fetchone()
            await conn.commit()
            return row is not None

        return await self._run_with_retries("record_interview_answer", _update)

    async def get_recent_answered_interviews(
        self,
        *,
        season_id: Optional[int] = None,
        limit: int = 10,
        unused_by_hater_central_only: bool = False,
        unused_by_pundits_only: bool = False,
    ) -> List[InterviewRecord]:
        await self.ensure_schema()
        safe_limit = max(1, int(limit))

        async def _query(conn: psycopg.AsyncConnection[Any]) -> List[InterviewRecord]:
            clauses = ["status = 'answered'"]
            params: List[Any] = []
            if season_id is not None:
                clauses.append("season_id = %s")
                params.append(int(season_id))
            if unused_by_hater_central_only:
                clauses.append("hater_central_used_at IS NULL")
            if unused_by_pundits_only:
                clauses.append("pundits_used_at IS NULL")
            params.append(safe_limit)
            where_sql = " AND ".join(clauses)
            async with conn.cursor() as cur:
                await cur.execute(
                    f"""
                    SELECT {self._INTERVIEW_SELECT_COLS}
                    FROM player_interviews
                    WHERE {where_sql}
                    ORDER BY answered_at DESC, id DESC
                    LIMIT %s
                    """,
                    tuple(params),
                )
                rows = await cur.fetchall()
            return [self._row_to_interview(r) for r in rows]

        return await self._run_with_retries("get_recent_answered_interviews", _query)

    async def mark_interviews_used_by_hater_central(
        self,
        interview_ids: Sequence[int],
    ) -> None:
        clean_ids = sorted({int(i) for i in interview_ids if i is not None})
        if not clean_ids:
            return
        await self.ensure_schema()

        async def _update(conn: psycopg.AsyncConnection[Any]) -> None:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE player_interviews
                    SET hater_central_used_at = COALESCE(hater_central_used_at, NOW())
                    WHERE id = ANY(%s)
                    """,
                    (clean_ids,),
                )
            await conn.commit()

        await self._run_with_retries("mark_interviews_used_by_hater_central", _update)

    async def mark_interviews_used_by_pundits(
        self,
        interview_ids: Sequence[int],
    ) -> None:
        clean_ids = sorted({int(i) for i in interview_ids if i is not None})
        if not clean_ids:
            return
        await self.ensure_schema()

        async def _update(conn: psycopg.AsyncConnection[Any]) -> None:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE player_interviews
                    SET pundits_used_at = COALESCE(pundits_used_at, NOW())
                    WHERE id = ANY(%s)
                    """,
                    (clean_ids,),
                )
            await conn.commit()

        await self._run_with_retries("mark_interviews_used_by_pundits", _update)


def build_state_store(state_database_url: str) -> StateStore:
    """Return PostgresStateStore when STATE_DATABASE_URL is configured, else MemoryStateStore."""
    if state_database_url and state_database_url.strip():
        return PostgresStateStore(state_database_url.strip())
    return MemoryStateStore()
