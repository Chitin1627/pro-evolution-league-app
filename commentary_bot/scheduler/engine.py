"""24/7 asyncio scheduler engine (zero open DB connections while sleeping, feature-agnostic delivery)."""

import asyncio
from datetime import datetime, timedelta
import gc
import logging
import random
from typing import Dict, Optional, Tuple

from commentary_bot.config import IST, QuietHoursConfig, Settings
from commentary_bot.db.snapshot import load_season_snapshot
from commentary_bot.db.state_store import PostRecord, StateStore
from commentary_bot.delivery.telegram import TelegramSender
from commentary_bot.features.base import BaseFeature, FeatureResult
from commentary_bot.features.models import FeatureSchedule
from commentary_bot.llm.runner import GeminiRunner

logger = logging.getLogger(__name__)


def _in_quiet_hours(hour: int, quiet: QuietHoursConfig) -> bool:
    start_h = quiet.start_hour_ist % 24
    end_h = quiet.end_hour_ist % 24
    if not quiet.enabled or start_h == end_h:
        return False
    if start_h < end_h:
        return start_h <= hour < end_h
    return hour >= start_h or hour < end_h


def _shift_out_of_quiet_hours(dt_ist: datetime, quiet: QuietHoursConfig) -> datetime:
    if not _in_quiet_hours(dt_ist.hour, quiet):
        return dt_ist

    target = dt_ist.replace(
        hour=quiet.end_hour_ist % 24,
        minute=random.randint(2, 45),
        second=0,
        microsecond=0,
    )
    if target <= dt_ist:
        target += timedelta(days=1)
    return target


def _compute_next_slot(
    now_ist: datetime,
    schedule: FeatureSchedule,
    quiet: QuietHoursConfig,
    initial_boot: bool = False,
) -> datetime:
    lo = max(1, min(schedule.posts_per_week_min, schedule.posts_per_week_max))
    hi = max(lo, schedule.posts_per_week_max)
    weekly_target = random.randint(lo, hi)
    avg_gap_hours = 168.0 / weekly_target
    jittered_hours = avg_gap_hours * random.uniform(0.55, 1.35)
    if initial_boot:
        delay_hours = max(0.25, min(jittered_hours, avg_gap_hours * 0.75))
    else:
        delay_hours = max(schedule.min_gap_hours, jittered_hours)

    candidate = now_ist + timedelta(hours=delay_hours)
    return _shift_out_of_quiet_hours(candidate, quiet)


class SchedulerEngine:
    """Runs enabled features on independent randomized weekly schedules defined in each feature's `pipeline.yaml`."""

    def __init__(
        self,
        settings: Settings,
        features: Dict[str, BaseFeature],
        state_store: StateStore,
        llm_runner: GeminiRunner,
        telegram_sender: TelegramSender,
    ) -> None:
        self._settings = settings
        self._features = features
        self._state_store = state_store
        self._llm_runner = llm_runner
        self._telegram_sender = telegram_sender
        self._schedules: Dict[str, FeatureSchedule] = {}
        self._next_run: Dict[str, datetime] = {}
        self._failure_streaks: Dict[str, int] = {}
        self._last_any_post_at: Optional[datetime] = None
        self._boot_pending: set[str] = set()

    def _init_schedules(self) -> None:
        now_ist = datetime.now(IST)
        for name, feature in self._features.items():
            pipeline = feature.load_pipeline()
            sched = pipeline.schedule
            self._schedules[name] = sched
            if sched.enabled:
                feature.validate_startup()
                if self._settings.trigger_on_boot:
                    slot = now_ist + timedelta(seconds=len(self._boot_pending))
                    self._boot_pending.add(name)
                    logger.info(
                        "TRIGGER_ON_BOOT=true: running '%s' immediately at %s",
                        feature.name,
                        slot.isoformat(),
                    )
                else:
                    slot = _compute_next_slot(
                        now_ist, sched, self._settings.quiet_hours, initial_boot=True
                    )
                    logger.info("Scheduled initial '%s' run at %s", feature.name, slot.isoformat())
                self._next_run[name] = slot
                self._failure_streaks[name] = 0

    async def _deliver_result(self, feature_name: str, result: FeatureResult) -> Tuple[int, str]:
        if result.image_bytes is not None and result.audio_bytes is not None:
            try:
                _photo_id, audio_msg_id = await self._telegram_sender.send_photo_with_audio_reply(
                    result.image_bytes,
                    result.audio_bytes,
                    audio_caption=result.text or None,
                    photo_filename="pundits_poster.png",
                    audio_filename=result.audio_filename,
                )
                return audio_msg_id, "photo_audio"
            except Exception as exc:
                logger.warning(
                    "Poster+audio upload for '%s' failed (%s); falling back to plain text.",
                    feature_name,
                    exc,
                )
                msg_id = await self._telegram_sender.send_message(result.text)
                return msg_id, "text"

        if result.image_bytes is not None:
            try:
                msg_id = await self._telegram_sender.send_photo(result.image_bytes)
                return msg_id, "photo"
            except Exception as exc:
                logger.warning(
                    "Image upload for '%s' failed (%s); falling back to plain text.",
                    feature_name,
                    exc,
                )
                msg_id = await self._telegram_sender.send_message(result.text)
                return msg_id, "text"

        if result.audio_bytes is not None:
            try:
                msg_id = await self._telegram_sender.send_audio(
                    result.audio_bytes,
                    caption=result.text or None,
                    filename=result.audio_filename,
                )
                return msg_id, "audio"
            except Exception as exc:
                logger.warning(
                    "Audio upload for '%s' failed (%s); falling back to plain text.",
                    feature_name,
                    exc,
                )
                msg_id = await self._telegram_sender.send_message(result.text)
                return msg_id, "text"

        msg_id = await self._telegram_sender.send_message(result.text)
        return msg_id, "text"

    async def run_forever(self) -> None:
        """Sleep until each enabled feature's next slot, execute, deliver, and reschedule safely."""
        self._init_schedules()
        if not self._next_run:
            raise RuntimeError("No features have `schedule.enabled: true` in their `pipeline.yaml`.")

        while True:
            try:
                feature_name, target_dt = min(self._next_run.items(), key=lambda kv: kv[1])
                now_ist = datetime.now(IST)

                if self._last_any_post_at is not None and feature_name not in self._boot_pending:
                    min_allowed = self._last_any_post_at + timedelta(
                        minutes=self._settings.global_min_gap_minutes
                    )
                    if target_dt < min_allowed:
                        target_dt = _shift_out_of_quiet_hours(
                            min_allowed, self._settings.quiet_hours
                        )
                        self._next_run[feature_name] = target_dt
                        continue

                delay_seconds = max(0.0, (target_dt - now_ist).total_seconds())
                if delay_seconds > 0:
                    logger.info(
                        "Sleeping %.1f mins until next '%s' post (%s).",
                        delay_seconds / 60.0,
                        feature_name,
                        target_dt.strftime("%Y-%m-%d %H:%M IST"),
                    )
                    await asyncio.sleep(delay_seconds)

                await self._execute_once(feature_name)
            except asyncio.CancelledError:
                logger.info("Scheduler loop cancelled cleanly; shutting down.")
                raise
            except Exception:
                logger.exception("Unexpected error in scheduler outer loop; recovering in 60s.")
                await asyncio.sleep(60.0)

    async def _execute_once(self, feature_name: str) -> None:
        feature = self._features[feature_name]
        sched = feature.load_pipeline().schedule
        self._schedules[feature_name] = sched
        now_ist = datetime.now(IST)
        snapshot = None
        custom_next_slot: Optional[datetime] = None

        try:
            supports_prev = feature_name in ("hater_central", "pundits")
            snapshot = await load_season_snapshot(
                self._settings.league_database_url,
                check_season_live=True,
                allow_previous_season_fallback=supports_prev,
                include_previous_season=supports_prev,
            )
            if snapshot is None:
                logger.info(
                    "season_live is False; sleeping %.1f hrs before next check.",
                    self._settings.inactive_season_poll_hours,
                )
                custom_next_slot = _shift_out_of_quiet_hours(
                    now_ist + timedelta(hours=self._settings.inactive_season_poll_hours),
                    self._settings.quiet_hours,
                )
                return

            if not snapshot.teams:
                logger.warning("season_live is True but no teams exist yet; rechecking in 2 hrs.")
                custom_next_slot = _shift_out_of_quiet_hours(
                    now_ist + timedelta(hours=2.0),
                    self._settings.quiet_hours,
                )
                return

            result = await feature.generate(
                snapshot=snapshot,
                state_store=self._state_store,
                llm_runner=self._llm_runner,
                now_ist=now_ist,
                tweet_card_override=self._settings.tweet_card_image_override,
            )
            msg_id, delivery_mode = await self._deliver_result(feature_name, result)
            await self._state_store.record_post(
                PostRecord(
                    branch=feature.name,
                    primary_targets=result.primary_targets,
                    focal_targets=result.focal_targets,
                    slander_names=result.slander_names,
                    angle=result.angle,
                    message_text=result.text,
                    season_key=snapshot.season_key,
                    format_style=result.format_style,
                    matchweek=result.matchweek or snapshot.current_matchweek,
                    scratchpad=result.scratchpad,
                    tools_used=result.tools_used,
                    writer_model=result.writer_model,
                    delivery_mode=delivery_mode,
                    telegram_message_id=msg_id,
                )
            )
            if result.used_interview_ids:
                if feature.name == "hater_central":
                    await self._state_store.mark_interviews_used_by_hater_central(
                        result.used_interview_ids
                    )
                elif feature.name == "pundits":
                    await self._state_store.mark_interviews_used_by_pundits(
                        result.used_interview_ids
                    )
            self._last_any_post_at = datetime.now(IST)
            self._failure_streaks[feature_name] = 0
            logger.info(
                "Posted '%s' message_id=%s mode=%s | angle=%s | format=%s | primary=%s | focal=%s | slander=%s | model=%s",
                feature.name,
                msg_id,
                delivery_mode,
                result.angle,
                result.format_style,
                result.primary_targets,
                result.focal_targets,
                result.slander_names,
                result.writer_model,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            streak = self._failure_streaks.get(feature_name, 0) + 1
            self._failure_streaks[feature_name] = streak
            retry_mins = min(sched.min_gap_hours * 60.0, 15.0 * (2 ** min(streak - 1, 4)))
            custom_next_slot = _shift_out_of_quiet_hours(
                datetime.now(IST) + timedelta(minutes=retry_mins),
                self._settings.quiet_hours,
            )
            logger.exception(
                "Feature '%s' failed (consecutive failures=%d); retrying in %.0f mins at %s.",
                feature_name,
                streak,
                retry_mins,
                custom_next_slot.strftime("%Y-%m-%d %H:%M IST"),
            )
        finally:
            self._boot_pending.discard(feature_name)
            snapshot = None
            gc.collect()
            if custom_next_slot is not None:
                self._next_run[feature_name] = custom_next_slot
            else:
                self._next_run[feature_name] = _compute_next_slot(
                    datetime.now(IST),
                    sched,
                    self._settings.quiet_hours,
                    initial_boot=False,
                )
