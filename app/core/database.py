from __future__ import annotations

from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy import inspect
from sqlalchemy.schema import CreateColumn

from app.core.config import get_settings


class Base(DeclarativeBase):
    """Базовый класс декларативных моделей SQLAlchemy."""


_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def create_engine(database_url: str | None = None) -> AsyncEngine:
    url = database_url or get_settings().database_url
    return create_async_engine(url, echo=False, pool_pre_ping=True, hide_parameters=True)


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )


async def init_db(engine: AsyncEngine | None = None) -> None:
    # Импорт внутри функции регистрирует все модели в Base.metadata без циклов.
    from app.core import models  # noqa: F401

    target_engine = engine or get_engine()
    async with target_engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        if connection.dialect.name == "sqlite":
            await connection.run_sync(_upgrade_sqlite)


def _upgrade_sqlite(connection):
    """Additive v1 → v2 migration. Use ORM defaults, never rebuild user tables."""
    additions = {
        "fp_accounts": ("nudge_hours", "chats_initialized"),
        "price_rules": ("dry_run", "ignore_dumpers_percent", "target_position"),
        "lots": ("description", "ai_instructions", "auto_delivery_enabled", "delivery_template",
                 "auto_bump_enabled", "next_bump_at"),
        "orders": ("buyer_id", "checked_at", "lot_verified", "delivery_pending", "nudge_sent_at", "paid_at"),
        "chat_threads": ("needs_human", "ai_draft", "ai_draft_meta"),
        "chat_messages": ("is_automatic",),
    }
    inspector = inspect(connection)
    for table, names in additions.items():
        existing = {column["name"] for column in inspector.get_columns(table)}
        for name in names:
            if name not in existing:
                ddl = CreateColumn(Base.metadata.tables[table].c[name]).compile(
                    dialect=connection.dialect
                )
                connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {ddl}")


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        _engine = create_engine()
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = create_session_factory(get_engine())
    return _session_factory


async def get_session() -> AsyncIterator[AsyncSession]:
    session_factory = get_session_factory()
    async with session_factory() as session:
        yield session


async def close_db() -> None:
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None
