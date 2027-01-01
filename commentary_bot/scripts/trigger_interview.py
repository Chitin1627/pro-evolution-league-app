"""CLI helper to dry-run or send post-match player interview questions for a match ID."""

import argparse
import asyncio
import logging
from pathlib import Path
import sys

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from commentary_bot.config import Settings  # noqa: E402
from commentary_bot.db.state_store import build_state_store  # noqa: E402
from commentary_bot.delivery.telegram import TelegramSender  # noqa: E402
from commentary_bot.features.player_interview import (  # noqa: E402
    InterviewListener,
    InterviewTranscriber,
    generate_and_send_match_interviews,
    load_interview_config,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpx2").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


async def _run(args: argparse.Namespace) -> None:
    settings = Settings.from_env()
    need_telegram = bool(args.send or args.listen_only)
    settings.validate_required(require_telegram=need_telegram)

    state_store = build_state_store(settings.state_database_url)
    await state_store.ensure_schema()

    sender = (
        TelegramSender(bot_token=settings.telegram_bot_token, chat_id=settings.telegram_chat_id)
        if need_telegram
        else None
    )

    if args.listen_only:
        assert sender is not None
        cfg = load_interview_config()
        transcriber = InterviewTranscriber(api_keys=settings.gemini_api_keys, config=cfg)
        listener = InterviewListener(
            settings=settings,
            state_store=state_store,
            telegram_sender=sender,
            transcriber=transcriber,
            config=cfg,
        )
        max_sec = float(args.listen_sec) if args.listen_sec > 0 else None
        await listener.run_forever(max_seconds=max_sec)
        return

    if args.match_id is None:
        raise SystemExit("--match-id is required unless --listen-only is used.")

    allowed_players = (
        [part.strip() for part in args.only_players.split(",") if part.strip()]
        if args.only_players
        else None
    )

    records = await generate_and_send_match_interviews(
        settings=settings,
        state_store=state_store,
        telegram_sender=sender,
        match_id=args.match_id,
        season_id=args.season_id,
        allowed_players=allowed_players,
        dry_run=not args.send,
        force=args.force,
    )

    if not records:
        print(f"No interview questions generated for match_id={args.match_id}.")
        return

    mode_label = "SENT" if args.send else "DRY-RUN"
    print(f"\n=== PLAYER INTERVIEW ({mode_label}) — match_id={args.match_id} ===")
    for rec in records:
        tg_tag = (
            f"@{rec.target_telegram_username}"
            if rec.target_telegram_username
            else f"tg_id={rec.target_telegram_user_id}"
        )
        print(
            f"\n[{rec.question_index}/3] role={rec.role_slot} | "
            f"To: {rec.target_player_name} ({rec.target_team_name}, {tg_tag}) | "
            f"msg_id={rec.telegram_message_id} | model={rec.generator_model}\n"
            f"  Q ({rec.question_angle}): {rec.question_text}"
        )
    print("\n============================================================")

    if args.send and args.listen_sec > 0 and sender is not None:
        cfg = load_interview_config()
        transcriber = InterviewTranscriber(api_keys=settings.gemini_api_keys, config=cfg)
        listener = InterviewListener(
            settings=settings,
            state_store=state_store,
            telegram_sender=sender,
            transcriber=transcriber,
            config=cfg,
        )
        await listener.run_forever(max_seconds=float(args.listen_sec))


def main() -> None:
    if sys.platform == "win32" and hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    parser = argparse.ArgumentParser(
        description="Generate (and optionally send) 3 dynamic post-match player interview questions."
    )
    parser.add_argument("--match-id", type=int, default=None, help="League match ID to interview.")
    parser.add_argument("--season-id", type=int, default=None, help="Optional season ID override.")
    parser.add_argument(
        "--only-players",
        type=str,
        default="",
        help="Comma-separated player names/usernames allowed to be tagged (e.g. Chitin,gaurav,PRIYANK).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="Preview without sending (default).")
    mode.add_argument("--send", action="store_true", help="Send the 3 Telegram messages and store rows.")
    parser.add_argument("--force", action="store_true", help="Send even if interviews already exist for the match.")
    parser.add_argument(
        "--listen-only",
        action="store_true",
        help="Do not generate/send questions; just listen for voice-note replies.",
    )
    parser.add_argument(
        "--listen-sec",
        type=int,
        default=0,
        help="Seconds to listen for voice-note replies (0 = indefinitely with --listen-only).",
    )
    args = parser.parse_args()
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
