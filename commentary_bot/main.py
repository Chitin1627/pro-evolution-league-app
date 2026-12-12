"""24/7 FadeHost entrypoint for the AI Commentary & Banter Bot."""

from pathlib import Path
import sys

# Ensure parent repo directory is on sys.path so FadeHost can start the bot
# either with Root Directory = `commentary_bot` (`python main.py`) or from repo root.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import asyncio  # noqa: E402
import logging  # noqa: E402
import signal  # noqa: E402

from commentary_bot.config import Settings  # noqa: E402
from commentary_bot.db.state_store import build_state_store  # noqa: E402
from commentary_bot.delivery.telegram import TelegramSender  # noqa: E402
from commentary_bot.features.registry import build_feature_registry  # noqa: E402
from commentary_bot.llm.runner import GeminiRunner  # noqa: E402
from commentary_bot.scheduler.engine import SchedulerEngine  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Prevent httpx from logging full Telegram bot token URLs at INFO level
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpx2").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)


async def _async_main() -> None:
    settings = Settings.from_env()
    settings.validate_required(require_telegram=True)

    features = build_feature_registry()
    enabled_names = []
    for name, feat in features.items():
        pipeline = feat.load_pipeline()
        if pipeline.schedule.enabled:
            feat.validate_startup()
            enabled_names.append(name)

    state_store = build_state_store(settings.state_database_url)
    for name, feat in features.items():
        mem = feat.load_pipeline().memory
        state_store.configure_feature(
            name,
            max_stored_posts=mem.max_stored_posts,
            store_message_text=mem.store_message_text,
        )
    await state_store.ensure_schema()

    llm_runner = GeminiRunner(api_keys=settings.gemini_api_keys)
    telegram_sender = TelegramSender(
        bot_token=settings.telegram_bot_token,
        chat_id=settings.telegram_chat_id,
    )

    engine = SchedulerEngine(
        settings=settings,
        features=features,
        state_store=state_store,
        llm_runner=llm_runner,
        telegram_sender=telegram_sender,
    )

    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()
    if sys.platform != "win32" and main_task is not None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, main_task.cancel)
            except NotImplementedError:
                pass

    logger.info(
        "Starting commentary_bot scheduler (enabled=%s, state_store=%s, api_keys=%s).",
        enabled_names,
        type(state_store).__name__,
        list(llm_runner.available_key_ids),
    )
    try:
        await engine.run_forever()
    except asyncio.CancelledError:
        logger.info("Received shutdown signal; commentary_bot exiting cleanly.")


def main() -> None:
    if sys.platform == "win32" and hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        asyncio.run(_async_main())
    except KeyboardInterrupt:
        logger.info("commentary_bot stopped via KeyboardInterrupt.")


if __name__ == "__main__":
    main()
