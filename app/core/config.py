from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


from app.core.paths import DATA_DIR


def default_database():
    # A v2.2 installation may have left DATABASE_URL unset.
    name = "funpay-pilot.db" if (DATA_DIR / "funpay-pilot.db").exists() else "funpay_pilot.db"
    return "sqlite+aiosqlite:///./" + name


class Settings(BaseSettings):
    """Настройки приложения, загружаемые из окружения и .env."""

    model_config = SettingsConfigDict(
        env_file=DATA_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_secret_key: str = Field(default="", repr=False)
    database_url: str = Field(default_factory=default_database)
    funpay_utc_offset_minutes: int = Field(default=180, ge=-720, le=840)
    default_check_interval_sec: int = Field(default=120, gt=0)
    repricer_interval_sec: int | None = Field(default=None, gt=0)
    analytics_sync_interval_sec: int | None = Field(default=None, gt=0)
    chat_poll_interval_sec: int | None = Field(default=None, gt=0)
    repricer_dry_run: bool = True
    dashboard_password: str = Field(default="", repr=False)
    order_pages_per_cycle: int = Field(5, ge=1, le=100)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
