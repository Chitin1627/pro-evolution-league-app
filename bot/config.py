from dataclasses import dataclass
from datetime import timedelta, timezone, tzinfo
import os
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

load_dotenv()


def _load_ist() -> tzinfo:
    try:
        return ZoneInfo("Asia/Kolkata")
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=5, minutes=30))


IST: tzinfo = _load_ist()


@dataclass(frozen=True)
class BotSettings:
    telegram_bot_token: str
    telegram_group_chat_id: int
    api_base_url: str
    app_public_url: str
    bot_webhook_secret: str
    database_url: str

    @classmethod
    def from_env(cls) -> "BotSettings":
        api_base = (os.getenv("API_BASE_URL") or "").strip().rstrip("/")
        app_pub = (os.getenv("APP_PUBLIC_URL") or api_base).strip().rstrip("/")
        group_raw = (os.getenv("TELEGRAM_GROUP_CHAT_ID") or "0").strip()

        return cls(
            telegram_bot_token=(os.getenv("TELEGRAM_BOT_TOKEN") or "").strip(),
            telegram_group_chat_id=int(group_raw) if group_raw else 0,
            api_base_url=api_base,
            app_public_url=app_pub,
            bot_webhook_secret=(os.getenv("BOT_WEBHOOK_SECRET") or "").strip(),
            database_url=(os.getenv("DATABASE_URL") or "").strip(),
        )

    def validate_required(self) -> None:
        missing = []
        if not self.telegram_bot_token:
            missing.append("TELEGRAM_BOT_TOKEN")
        if not self.database_url:
            missing.append("DATABASE_URL")
        if missing:
            raise RuntimeError(
                f"Missing required environment variables: {', '.join(missing)}"
            )
