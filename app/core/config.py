from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Настройки приложения, загружаемые из окружения и .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_secret_key: str = Field(default="", repr=False)
    database_url: str = Field(default="sqlite+aiosqlite:///./funpay-pilot.db")
    funpay_utc_offset_minutes: int = Field(default=180, ge=-720, le=840)
    default_check_interval_sec: int = Field(default=120, gt=0)
    repricer_interval_sec: int | None = Field(default=None, gt=0)
    analytics_sync_interval_sec: int | None = Field(default=None, gt=0)
    chat_poll_interval_sec: int | None = Field(default=None, gt=0)
    repricer_dry_run: bool = True
    dashboard_password: str = Field(default="", repr=False)
    telegram_bot_token: str = Field(default="", repr=False)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
