import os
from dotenv import load_dotenv

load_dotenv()


class Settings:
    """Application configuration loaded from environment variables."""

    DATABASE_URL: str = os.getenv("DATABASE_URL", "sqlite:///./efootball_league.db")
    JWT_SECRET_KEY: str = os.getenv(
        "JWT_SECRET_KEY", "super-secret-efootball-2v2-jwt-key-change-in-production"
    )
    JWT_ALGORITHM: str = os.getenv("JWT_ALGORITHM", "HS256")
    ACCESS_TOKEN_EXPIRE_MINUTES: int = int(
        os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "1440")
    )

    ADMIN_NAME: str = os.getenv("ADMIN_NAME", "League Commissioner")
    ADMIN_EFOOTBALL_USERNAME: str = os.getenv(
        "ADMIN_EFOOTBALL_USERNAME", "admin_efootball"
    )
    ADMIN_PASSWORD: str = os.getenv("ADMIN_PASSWORD", "AdminPassword123!")

    TELEGRAM_BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
    TELEGRAM_GROUP_CHAT_ID: str = os.getenv("TELEGRAM_GROUP_CHAT_ID", "")
    APP_PUBLIC_URL: str = os.getenv("APP_PUBLIC_URL", "")
    BOT_WEBHOOK_SECRET: str = os.getenv("BOT_WEBHOOK_SECRET", "")

    # Optional Post-Match Player Interview Integration (Render -> Commentary Bot)
    COMMENTARY_BOT_TOKEN: str = os.getenv("COMMENTARY_BOT_TOKEN", "")
    COMMENTARY_CHAT_ID: str = os.getenv("COMMENTARY_CHAT_ID", "")
    STATE_DATABASE_URL: str = os.getenv("STATE_DATABASE_URL", "")
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "")
    GEMINI_API_KEY_2: str = os.getenv("GEMINI_API_KEY_2", "")

    # Admin-Assisted Password Reset Configuration
    APP_BASE_URL: str = os.getenv("APP_BASE_URL", "").strip().rstrip("/")
    PASSWORD_RESET_TOKEN_EXPIRE_MINUTES: int = int(
        os.getenv("PASSWORD_RESET_TOKEN_EXPIRE_MINUTES", "30")
    )


settings = Settings()

