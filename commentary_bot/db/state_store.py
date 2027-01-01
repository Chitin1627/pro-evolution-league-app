"""StateStore interface: MemoryStateStore (RAM fallback) and PostgresStateStore (per-feature NeonDB tables)."""

import asyncio
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import json
import logging
import re
from typing import Any, Awaitable, Callable, Deque, Dict, List, Optional, Protocol, Tuple, TypeVar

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


class MemoryStateStore:
    """
    Zero-DB in-memory ring buffer fallback for anti-repetition cooldowns when STATE_DATABASE_URL is blank.
    """

    def __init__(self, maxlen: int = 50) -> None:
        self._default_maxlen = max(1, int(maxlen))
        self._posts_by_branch: Dict[str, Deque[PostRecord]] = {}
        self._limits_by_branch: Dict[str, int] = {}
        self._store_text_by_branch: Dict[str, bool] = {}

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
            await conn.commit()

        await self._run_with_retries("ensure_schema", _init)
        self._schema_ready = True
        logger.info("StateDB schema verified (tables: %s).", ", ".join(FEATURE_TABLES.values()))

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


def build_state_store(state_database_url: str) -> StateStore:
    """Return PostgresStateStore when STATE_DATABASE_URL is configured, else MemoryStateStore."""
    if state_database_url and state_database_url.strip():
        return PostgresStateStore(state_database_url.strip())
    return MemoryStateStore()
