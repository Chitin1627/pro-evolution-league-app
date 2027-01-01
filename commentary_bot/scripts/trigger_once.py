"""CLI helper to trigger feature posts on demand locally (--dry-run or --send)."""

from pathlib import Path
import sys

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import argparse  # noqa: E402
import asyncio  # noqa: E402
import logging  # noqa: E402
from typing import Optional  # noqa: E402

from commentary_bot.config import Settings  # noqa: E402
from commentary_bot.db.snapshot import load_season_snapshot  # noqa: E402
from commentary_bot.db.state_store import MemoryStateStore, PostRecord, build_state_store  # noqa: E402
from commentary_bot.delivery.telegram import TelegramSender  # noqa: E402
from commentary_bot.features.hater_central.tweet_card import render_tweet_png  # noqa: E402
from commentary_bot.features.registry import build_feature_registry  # noqa: E402
from commentary_bot.llm.runner import GeminiRunner  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpx2").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


async def _run(
    feature_name: str,
    send: bool,
    ignore_season_live: bool,
    count: int,
    forced_format: Optional[str],
    show_scratchpad: bool,
    save_image: Optional[str],
    force_text: bool,
    memory_only: bool,
    season_id: Optional[int] = None,
    target_filter: Optional[str] = None,
    forced_angle: Optional[str] = None,
) -> None:
    settings = Settings.from_env()
    settings.validate_required(require_telegram=send)

    features = build_feature_registry()
    if feature_name not in features:
        raise ValueError(
            f"Unknown feature '{feature_name}'. Available: {list(features)}"
        )

    feature = features[feature_name]
    feature.validate_startup()

    supports_prev = feature_name in ("hater_central", "pundits")
    snapshot = await load_season_snapshot(
        settings.league_database_url,
        check_season_live=not ignore_season_live,
        season_id=season_id,
        allow_previous_season_fallback=supports_prev,
        include_previous_season=supports_prev,
    )
    if snapshot is None:
        print("season_live is False (pass --ignore-season-live to test anyway).")
        return

    llm_runner = GeminiRunner(api_keys=settings.gemini_api_keys)
    state_store = MemoryStateStore() if memory_only else build_state_store(settings.state_database_url)
    mem = feature.load_pipeline().memory
    state_store.configure_feature(
        feature.name,
        max_stored_posts=mem.max_stored_posts,
        store_message_text=mem.store_message_text,
    )
    await state_store.ensure_schema()

    for idx in range(1, max(1, count) + 1):
        gen_kwargs = {
            "snapshot": snapshot,
            "state_store": state_store,
            "llm_runner": llm_runner,
            "forced_format": forced_format,
            "force_text": force_text,
            "tweet_card_override": settings.tweet_card_image_override,
        }
        if feature.name in ("hater_central", "pundits"):
            if target_filter:
                gen_kwargs["target_filter"] = [
                    t.strip() for t in target_filter.split(",") if t.strip()
                ]
            if forced_angle:
                gen_kwargs["forced_angle"] = forced_angle
        result = await feature.generate(**gen_kwargs)

        print(f"\n{'=' * 55} [Post {idx}/{max(1, count)}]")
        if show_scratchpad and result.scratchpad:
            print(f"[scratchpad]: {result.scratchpad}\n" + "-" * 55)
        print(result.text)
        print("=" * 55)
        print(
            f"meta -> angle={result.angle} | format={result.format_style} "
            f"| primary={result.primary_targets} | focal={result.focal_targets} "
            f"| slander={result.slander_names} | interviews={result.used_interview_ids} "
            f"| model={result.writer_model}"
        )

        png_bytes = result.image_bytes
        if save_image:
            if png_bytes is None and feature.name == "hater_central":
                png_bytes = await asyncio.to_thread(render_tweet_png, result.text)
            if png_bytes is not None:
                out_path = Path(save_image)
                if count > 1:
                    out_path = out_path.with_name(f"{out_path.stem}_{idx}{out_path.suffix}")
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(png_bytes)
                print(f"Saved tweet card PNG -> {out_path}")

        delivery_mode = "dry_run"
        msg_id: Optional[int] = None
        if send:
            sender = TelegramSender(settings.telegram_bot_token, settings.telegram_chat_id)
            if not force_text and result.image_bytes is not None and result.audio_bytes is not None:
                photo_id, msg_id = await sender.send_photo_with_audio_reply(
                    result.image_bytes,
                    result.audio_bytes,
                    audio_caption=result.text or None,
                    photo_filename="pundits_poster.png",
                    audio_filename=result.audio_filename,
                )
                delivery_mode = "photo_audio"
                print(f"Sent poster+audio to Telegram! photo_id={photo_id}, audio_id={msg_id}")
            elif not force_text and result.image_bytes is not None:
                msg_id = await sender.send_photo(result.image_bytes)
                delivery_mode = "photo"
                print(f"Sent to Telegram! message_id={msg_id} (mode={delivery_mode})")
            elif not force_text and result.audio_bytes is not None:
                msg_id = await sender.send_audio(
                    result.audio_bytes,
                    caption=result.text or None,
                    filename=result.audio_filename,
                )
                delivery_mode = "audio"
                print(f"Sent to Telegram! message_id={msg_id} (mode={delivery_mode})")
            else:
                msg_id = await sender.send_message(result.text)
                delivery_mode = "text"
                print(f"Sent to Telegram! message_id={msg_id} (mode={delivery_mode})")

        await state_store.record_post(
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
        if send and result.used_interview_ids:
            if feature.name == "hater_central":
                await state_store.mark_interviews_used_by_hater_central(result.used_interview_ids)
            elif feature.name == "pundits":
                await state_store.mark_interviews_used_by_pundits(result.used_interview_ids)


def main() -> None:
    parser = argparse.ArgumentParser(description="Manually trigger commentary_bot features on demand.")
    parser.add_argument("branch", nargs="?", default="hater_central", help="Feature name (default: hater_central)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Print post to terminal without sending to Telegram (default)")
    mode.add_argument("--send", action="store_true", help="Send generated post to configured TELEGRAM_CHAT_ID")
    parser.add_argument("--ignore-season-live", action="store_true", help="Run even if season_live is False")
    parser.add_argument("--count", type=int, default=1, help="Generate N consecutive posts to test cooldowns & format rotation")
    parser.add_argument("--format", default=None, help="Force a feature-specific post format (validated by the feature)")
    parser.add_argument("--show-scratchpad", action="store_true", help="Print Gemini's internal pun scratchpad")
    parser.add_argument("--save-image", default=None, help="Save rendered X.com tweet PNG to path")
    parser.add_argument("--text-only", action="store_true", help="Force plain-text Telegram delivery even if tweet_card_image=true")
    parser.add_argument("--memory-only", action="store_true", help="Use in-memory StateStore instead of STATE_DATABASE_URL for this run")
    parser.add_argument("--season", type=int, default=None, help="Optional season_id override (e.g. --season 1)")
    parser.add_argument("--target", default=None, help="Comma-separated target player/team filter for hater_central (e.g. Chitin,gaurav,PRIYANK)")
    parser.add_argument("--angle", default=None, help="Force an angle for hater_central (e.g. interview_receipts)")
    args = parser.parse_args()

    if sys.platform == "win32" and hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    asyncio.run(
        _run(
            feature_name=args.branch,
            send=bool(args.send),
            ignore_season_live=bool(args.ignore_season_live),
            count=args.count,
            forced_format=args.format,
            show_scratchpad=bool(args.show_scratchpad),
            save_image=args.save_image,
            force_text=bool(args.text_only),
            memory_only=bool(args.memory_only),
            season_id=args.season,
            target_filter=args.target,
            forced_angle=args.angle,
        )
    )


if __name__ == "__main__":
    main()
