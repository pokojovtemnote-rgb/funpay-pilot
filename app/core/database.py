from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy import inspect
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateColumn

from app.core.config import get_settings
from app.core.paths import DATA_DIR


class Base(DeclarativeBase):
    """Базовый класс декларативных моделей SQLAlchemy."""


_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def create_engine(database_url: str | None = None) -> AsyncEngine:
    url = make_url(database_url or get_settings().database_url)
    if (url.get_backend_name() == "sqlite" and url.database and url.database != ":memory:"
            and not url.database.startswith("file:") and not Path(url.database).is_absolute()):
        url = url.set(database=str(DATA_DIR / url.database))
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
    """Additive upgrades plus transactional removal of the single-item constraint."""
    additions = {
        "ai_settings": ("debounce_sec", "min_confidence_auto_send"),
        "fp_accounts": ("always_online_enabled", "review_guard", "nudge_hours", "chats_initialized"),
        "price_rules": ("marketplace_fee_percent", "withdrawal_fee_percent", "min_profit_rub", "dry_run", "ignore_dumpers_percent", "target_position"),
        "lots": ("auto_deactivate_on_empty", "description", "ai_instructions", "auto_delivery_enabled", "delivery_template",
                 "auto_bump_enabled", "next_bump_at"),
        "orders": ("needs_human", "review_rating", "review_draft", "buyer_id", "checked_at", "lot_verified", "delivery_pending", "nudge_sent_at", "paid_at"),
        "chat_threads": ("needs_human", "ai_draft", "ai_draft_meta"),
        "chat_messages": ("is_automatic",),
    }
    inspector = inspect(connection)
    # Begin DML before DDL so sqlite legacy transaction mode can roll back the rebuild.
    if any(c["column_names"] == ["order_id"] for c in inspector.get_unique_constraints("stock_items")):
        connection.exec_driver_sql("UPDATE stock_items SET id=id WHERE 0")
        connection.exec_driver_sql("ALTER TABLE stock_items RENAME TO stock_v21")
        connection.exec_driver_sql("DROP INDEX IF EXISTS ix_stock_available")
        table = Base.metadata.tables["stock_items"]
        table.create(connection)
        names = ", ".join(table.columns.keys())
        connection.exec_driver_sql(f"INSERT INTO stock_items ({names}) SELECT {names} FROM stock_v21")
        connection.exec_driver_sql("DROP TABLE stock_v21")
        connection.exec_driver_sql(
            "UPDATE orders SET cost_snapshot=NULL, net_profit=NULL WHERE cost_snapshot=0 "
            "AND NOT EXISTS (SELECT 1 FROM lots WHERE lots.id=orders.lot_id AND cost_price IS NOT NULL)"
        )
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
