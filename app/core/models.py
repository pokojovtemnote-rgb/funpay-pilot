from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Float,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class BaseModel(Base):
    """Общие поля всех таблиц: первичный ключ и время создания в UTC."""

    __abstract__ = True

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        nullable=False,
    )


class User(BaseModel):
    __tablename__ = "users"

    username: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    telegram_user_id: Mapped[str | None] = mapped_column(
        String(64), unique=True, nullable=True
    )
    telegram_chat_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="active", nullable=False)

    accounts: Mapped[list[FpAccount]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


class FpAccount(BaseModel):
    always_online_enabled: Mapped[bool] = mapped_column(default=False, server_default="0")
    review_guard: Mapped[bool] = mapped_column(default=False, server_default="0")
    __tablename__ = "fp_accounts"
    nudge_hours: Mapped[int | None] = mapped_column(Integer)
    chats_initialized: Mapped[bool] = mapped_column(default=False, server_default="0")
    __table_args__ = (
        UniqueConstraint("user_id", "fp_user_id", name="uq_fp_accounts_user_fp_user"),
    )

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    golden_key_enc: Mapped[str] = mapped_column(Text, nullable=False)
    user_agent: Mapped[str] = mapped_column(Text, nullable=False)
    proxy_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    fp_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fp_username: Mapped[str | None] = mapped_column(String(128), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    key_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    check_interval_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_sync_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    user: Mapped[User] = relationship(back_populates="accounts")
    lots: Mapped[list[Lot]] = relationship(
        back_populates="account", cascade="all, delete-orphan"
    )
    orders: Mapped[list[Order]] = relationship(
        back_populates="account", cascade="all, delete-orphan"
    )
    auto_replies: Mapped[list[AutoReplyRule]] = relationship(
        back_populates="account", cascade="all, delete-orphan"
    )
    chat_threads: Mapped[list[ChatThread]] = relationship(
        back_populates="account", cascade="all, delete-orphan"
    )
    logs: Mapped[list[ActivityLog]] = relationship(back_populates="account")


class Lot(BaseModel):
    auto_deactivate_on_empty: Mapped[bool] = mapped_column(default=False, server_default="0")
    __tablename__ = "lots"
    ai_instructions: Mapped[str] = mapped_column(Text, default="", server_default="")
    description: Mapped[str] = mapped_column(Text, default="", server_default="")
    auto_delivery_enabled: Mapped[bool] = mapped_column(default=False, server_default="0")
    delivery_template: Mapped[str] = mapped_column(
        Text, default="Спасибо за заказ #{order_id}! Ваш товар — {item}",
        server_default="Спасибо за заказ #{order_id}! Ваш товар — {item}",
    )
    auto_bump_enabled: Mapped[bool] = mapped_column(default=False, server_default="0")
    next_bump_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("account_id", "fp_lot_id", name="uq_lots_account_fp_lot"),
        Index("ix_lots_account_subcategory", "account_id", "subcategory_id"),
    )

    account_id: Mapped[int] = mapped_column(
        ForeignKey("fp_accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    fp_lot_id: Mapped[str] = mapped_column(String(64), nullable=False)
    category_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    subcategory_id: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), default="RUB", nullable=False)
    current_price: Mapped[int] = mapped_column(Integer, nullable=False)
    cost_price: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    observed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    account: Mapped[FpAccount] = relationship(back_populates="lots")
    price_rule: Mapped[PriceRule | None] = relationship(
        back_populates="lot", uselist=False, cascade="all, delete-orphan"
    )
    orders: Mapped[list[Order]] = relationship(back_populates="lot")


class PriceRule(BaseModel):
    marketplace_fee_percent: Mapped[float | None]
    withdrawal_fee_percent: Mapped[float] = mapped_column(default=0, server_default="0")
    min_profit_rub: Mapped[float] = mapped_column(default=0, server_default="0")
    __tablename__ = "price_rules"
    dry_run: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    ignore_dumpers_percent: Mapped[float] = mapped_column(Float, default=30.0, server_default="30")
    target_position: Mapped[int] = mapped_column(Integer, default=1, server_default="1")

    lot_id: Mapped[int] = mapped_column(
        ForeignKey("lots.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    include_keywords: Mapped[list[str]] = mapped_column(
        JSON, default=list, nullable=False
    )
    exclude_keywords: Mapped[list[str]] = mapped_column(
        JSON, default=list, nullable=False
    )
    competitor_whitelist: Mapped[list[str]] = mapped_column(
        JSON, default=list, nullable=False
    )
    min_price: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_price: Mapped[int | None] = mapped_column(Integer, nullable=True)
    step_rub: Mapped[int | None] = mapped_column(Integer, nullable=True)
    step_percent: Mapped[Decimal | None] = mapped_column(Numeric(6, 3), nullable=True)
    last_repriced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_price: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    paused_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    only_online: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    floor_strategy: Mapped[str] = mapped_column(
        String(32), default="hold_min", nullable=False
    )
    min_change_interval_sec: Mapped[int] = mapped_column(
        Integer, default=300, nullable=False
    )

    lot: Mapped[Lot] = relationship(back_populates="price_rule")


class Order(BaseModel):
    needs_human: Mapped[bool] = mapped_column(default=False, server_default="0")
    review_rating: Mapped[int | None]
    review_draft: Mapped[str | None]
    __tablename__ = "orders"
    buyer_id: Mapped[str | None] = mapped_column(String(64))
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # A partial title match may aid analytics, but must never choose a buyer's guide.
    lot_verified: Mapped[bool | None] = mapped_column()
    delivery_pending: Mapped[bool] = mapped_column(default=False, server_default="0")
    nudge_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("account_id", "fp_order_id", name="uq_orders_account_fp_order"),
        Index("ix_orders_account_status_created", "account_id", "status", "created_at"),
    )

    account_id: Mapped[int] = mapped_column(
        ForeignKey("fp_accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    fp_order_id: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    lot_id: Mapped[int | None] = mapped_column(
        ForeignKey("lots.id", ondelete="SET NULL"), nullable=True
    )
    buyer_username: Mapped[str | None] = mapped_column(String(128), nullable=True)
    quantity: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), default="RUB", nullable=False)
    buyer_paid: Mapped[int | None] = mapped_column(Integer, nullable=True)
    seller_payout: Mapped[int | None] = mapped_column(Integer, nullable=True)
    net_profit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_snapshot: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="unknown", nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    account: Mapped[FpAccount] = relationship(back_populates="orders")
    lot: Mapped[Lot | None] = relationship(back_populates="orders")


class AutoReplyRule(BaseModel):
    __tablename__ = "auto_replies"

    account_id: Mapped[int] = mapped_column(
        ForeignKey("fp_accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    trigger_keywords: Mapped[list[str]] = mapped_column(
        JSON, default=list, nullable=False
    )
    response_text: Mapped[str] = mapped_column(Text, nullable=False)
    priority: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cooldown_sec: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    account: Mapped[FpAccount] = relationship(back_populates="auto_replies")


class ActivityLog(BaseModel):
    __tablename__ = "logs"
    __table_args__ = (
        Index("ix_logs_account_created", "account_id", "created_at"),
        Index("ix_logs_buyer_created", "buyer_id", "created_at"),
        UniqueConstraint(
            "account_id",
            "event_type",
            "external_event_id",
            name="uq_logs_account_event_external",
        ),
    )

    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("fp_accounts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    level: Mapped[str] = mapped_column(String(16), default="INFO", nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    external_event_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    buyer_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    conversation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    telegram_chat_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    telegram_message_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    details: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    is_read: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    account: Mapped[FpAccount | None] = relationship(back_populates="logs")


class ChatThread(BaseModel):
    __tablename__ = "chat_threads"
    needs_human: Mapped[bool] = mapped_column(default=False, server_default="0")
    ai_draft: Mapped[str | None] = mapped_column(Text)
    ai_draft_meta: Mapped[dict | None] = mapped_column(JSON)
    __table_args__ = (
        UniqueConstraint("account_id", "chat_id", name="uq_chat_threads_account_chat"),
        Index("ix_chat_threads_account_active", "account_id", "is_active"),
    )

    account_id: Mapped[int] = mapped_column(
        ForeignKey("fp_accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    chat_id: Mapped[str] = mapped_column(String(64), nullable=False)
    node: Mapped[str] = mapped_column(String(128), nullable=False)
    buyer_username: Mapped[str | None] = mapped_column(String(128), nullable=True)
    buyer_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_message_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_message_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    unread_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    account: Mapped[FpAccount] = relationship(back_populates="chat_threads")
    messages: Mapped[list[ChatMessage]] = relationship(
        back_populates="thread",
        cascade="all, delete-orphan",
        order_by="ChatMessage.id",
    )


class ChatMessage(BaseModel):
    __tablename__ = "chat_messages"
    is_automatic: Mapped[bool] = mapped_column(default=False, server_default="0")
    __table_args__ = (
        UniqueConstraint(
            "account_id", "fp_message_id", name="uq_chat_messages_account_fp_message"
        ),
        Index("ix_chat_messages_thread_created", "thread_id", "created_at"),
    )

    account_id: Mapped[int] = mapped_column(
        ForeignKey("fp_accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    thread_id: Mapped[int] = mapped_column(
        ForeignKey("chat_threads.id", ondelete="CASCADE"), nullable=False, index=True
    )
    fp_message_id: Mapped[str] = mapped_column(String(128), nullable=False)
    author_username: Mapped[str | None] = mapped_column(String(128), nullable=True)
    author_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    direction: Mapped[str] = mapped_column(
        String(16), default="incoming", nullable=False
    )
    is_incoming: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_system: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    auto_reply_processed: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    thread: Mapped[ChatThread] = relationship(back_populates="messages")


class AutoReplyCooldown(BaseModel):
    __tablename__ = "auto_reply_cooldowns"
    __table_args__ = (
        UniqueConstraint(
            "account_id",
            "buyer_username",
            "rule_id",
            name="uq_auto_reply_cooldowns_account_buyer_rule",
        ),
    )

    account_id: Mapped[int] = mapped_column(
        ForeignKey("fp_accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    buyer_username: Mapped[str] = mapped_column(String(128), nullable=False)
    rule_id: Mapped[int] = mapped_column(
        ForeignKey("auto_replies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    last_replied_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class AiSettings(BaseModel):
    debounce_sec: Mapped[float] = mapped_column(default=5, server_default="5")
    min_confidence_auto_send: Mapped[float] = mapped_column(default=.75, server_default="0.75")
    __tablename__ = "ai_settings"

    account_id: Mapped[int] = mapped_column(ForeignKey("fp_accounts.id"), unique=True)
    enabled: Mapped[bool] = mapped_column(default=False)
    provider_type: Mapped[str] = mapped_column(default="local_ollama")
    base_url: Mapped[str] = mapped_column(default="http://localhost:11434/v1")
    api_key: Mapped[str | None] = mapped_column(Text)
    model_name: Mapped[str] = mapped_column(default="llama3.2")
    system_prompt: Mapped[str] = mapped_column(Text, default="")
    tone: Mapped[str] = mapped_column(default="friendly")
    auto_send: Mapped[bool] = mapped_column(default=False)
    max_history_messages: Mapped[int] = mapped_column(default=8)
    reply_delay_sec: Mapped[float] = mapped_column(default=2.0)


class StockItem(BaseModel):
    __tablename__ = "stock_items"
    __table_args__ = (Index("ix_stock_available", "lot_id", "is_sold", "order_id"),)

    lot_id: Mapped[int] = mapped_column(ForeignKey("lots.id"))
    content: Mapped[str] = mapped_column(Text)
    fingerprint: Mapped[str | None] = mapped_column(String(64), unique=True)
    is_sold: Mapped[bool] = mapped_column(default=False)
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"))
    sold_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ShopRecord(BaseModel):
    __abstract__ = True
    account_id: Mapped[int] = mapped_column(ForeignKey("fp_accounts.id"), index=True)


class BlockedBuyer(ShopRecord):
    __tablename__ = "blocked_buyers"
    __table_args__ = (UniqueConstraint("account_id", "buyer_username"),)
    buyer_username: Mapped[str]
    reason: Mapped[str] = mapped_column(default="")


class KnowledgeEntry(ShopRecord):
    __tablename__ = "knowledge_entries"
    lot_id: Mapped[int | None] = mapped_column(ForeignKey("lots.id"))
    title: Mapped[str]
    content: Mapped[str]
    keywords: Mapped[str] = mapped_column(default="")
    is_active: Mapped[bool] = mapped_column(default=True)


class AiExample(ShopRecord):
    __tablename__ = "ai_examples"
    question: Mapped[str]
    answer: Mapped[str]


class CopilotMessage(ShopRecord):
    __tablename__ = "copilot_messages"
    role: Mapped[str]
    text: Mapped[str]
    proposal: Mapped[dict | None] = mapped_column(JSON)
    pending: Mapped[bool] = mapped_column(default=False)


class AiMetric(ShopRecord):
    __tablename__ = "ai_metrics"
    outcome: Mapped[str]
    latency_ms: Mapped[int]
    tokens: Mapped[int | None]
