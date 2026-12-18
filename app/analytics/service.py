from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import select

from app.analytics.dates import order_time, shop_timezone
from app.core.models import ActivityLog, FpAccount, Lot, Order, utcnow
from app.funpay.client_factory import build_client_for_account
from app.funpay.parsers import FunPayOrder

REVENUE_STATUSES = frozenset({"paid", "closed", "completed"})
COMPLETED_STATUSES = frozenset({"closed", "completed"})

_PERIOD_ALIASES = {
    "today": "today",
    "day": "today",
    "сегодня": "today",
    "7d": "7d",
    "7days": "7d",
    "7_days": "7d",
    "week": "7d",
    "неделя": "7d",
    "7 дней": "7d",
    "30d": "30d",
    "30days": "30d",
    "30_days": "30d",
    "month": "30d",
    "месяц": "30d",
    "30 дней": "30d",
    "all": "all",
    "all_time": "all",
    "alltime": "all",
    "все": "all",
    "всё": "all",
    "все время": "all",
    "всё время": "all",
}


@dataclass(slots=True)
class TopLotProfit:
    lot_id: int | None
    title: str
    orders_count: int
    revenue: int
    total_cost: int
    net_profit: int

    @property
    def cost(self) -> int:
        return self.total_cost

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot_id,
            "title": self.title,
            "orders_count": self.orders_count,
            "revenue": self.revenue,
            "total_cost": self.total_cost,
            "net_profit": self.net_profit,
        }


@dataclass(slots=True)
class ProfitSummary:
    period: str
    account_id: int
    revenue: int
    total_cost: int
    net_profit: int
    paid_orders_count: int
    average_margin_percent: float
    top_lots: list[TopLotProfit] = field(default_factory=list)
    daily: list[dict] = field(default_factory=list)
    forecast_30d: int = 0
    orders_missing_cost: int = 0

    @property
    def confirmed_net_profit(self):
        return self.net_profit

    currency: str = "RUB"

    @property
    def orders_count(self) -> int:
        return self.paid_orders_count

    @property
    def total_revenue(self) -> int:
        return self.revenue

    @property
    def profit(self) -> int:
        return self.net_profit

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def to_dict(self) -> dict[str, Any]:
        return {
            "period": self.period,
            "account_id": self.account_id,
            "currency": self.currency,
            "revenue": self.revenue,
            "total_cost": self.total_cost,
            "net_profit": self.net_profit,
            "orders_missing_cost": self.orders_missing_cost,
            "confirmed_net_profit": self.net_profit,
            "paid_orders_count": self.paid_orders_count,
            "orders_count": self.paid_orders_count,
            "average_margin_percent": self.average_margin_percent,
            "top_lots": [lot.to_dict() for lot in self.top_lots],
            "daily": self.daily,
            "forecast_30d": self.forecast_30d,
        }

    as_dict = to_dict


@dataclass(frozen=True, slots=True)
class _LotSnapshot:
    lot_id: int
    fp_lot_id: str
    title: str
    cost_price: int | None


def _to_minor(rubles: Any) -> int:
    return int(
        (Decimal(str(rubles)) * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _normalize_title(value: Any) -> str:
    return " ".join(str(value or "").casefold().replace("ё", "е").split())


def _canonical_period(period: str) -> str:
    key = str(period or "").strip().casefold()
    canonical = _PERIOD_ALIASES.get(key)
    if canonical is None:
        raise ValueError(f"Unsupported analytics period: {period!r}")
    return canonical


def _match_lot(order: FunPayOrder, lots: list[_LotSnapshot]) -> _LotSnapshot | None:
    if order.lot_id:
        return next((lot for lot in lots if lot.fp_lot_id == str(order.lot_id)), None)
    normalized = _normalize_title(order.title)
    if not normalized:
        return None
    exact = [lot for lot in lots if _normalize_title(lot.title) == normalized]
    if exact:
        return exact[0] if len(exact) == 1 else None
    partial: list[_LotSnapshot] = []
    for lot in lots:
        lot_title = _normalize_title(lot.title)
        if lot_title and (lot_title in normalized or normalized in lot_title):
            partial.append(lot)
    if len(partial) == 1:
        return partial[0]
    return None


def order_profit(order: Order) -> int | None:
    if order.cost_snapshot is None:
        return None
    if order.net_profit is not None:
        return int(order.net_profit)
    return int(order.seller_payout or 0) - int(order.cost_snapshot or 0)


class AnalyticsService:
    def __init__(
        self,
        session_factory,
        client=None,
        *,
        client_provider=None,
        clock=utcnow,
    ) -> None:
        self._session_factory = session_factory
        self._client = client
        self._client_provider = client_provider
        self._clock = clock
        self._cursors = {}

    async def _resolve_client(self, account: FpAccount, explicit_client=None):
        client = explicit_client or self._client
        if client is not None:
            return client, False
        if self._client_provider is not None:
            produced = self._client_provider(account)
            if inspect.isawaitable(produced):
                produced = await produced
            return produced, True
        return build_client_for_account(account), True

    async def sync_orders(
        self,
        account_id: int,
        *,
        client=None,
        limit: int = 1000000,
    ) -> list[Order]:
        async with self._session_factory() as session:
            account = await session.get(FpAccount, account_id)
            if account is None:
                return []
            lot_rows = (
                await session.execute(select(Lot).where(Lot.account_id == account_id).order_by(Lot.id))
            ).scalars().all()
            lots = [
                _LotSnapshot(
                    lot_id=int(lot.id),
                    fp_lot_id=str(lot.fp_lot_id or ""),
                    title=str(lot.title or ""),
                    cost_price=lot.cost_price,
                )
                for lot in lot_rows
            ]

        deliverable = {lot.id for lot in lot_rows if lot.is_active and lot.auto_delivery_enabled}
        resolved_client, should_close = await self._resolve_client(account, client)
        try:
            if account_id in self._cursors:
                resolved_client.sales_cursor = self._cursors[account_id]
            remote_orders = await resolved_client.get_sales_orders(limit=limit)
            next_cursor = getattr(resolved_client, "sales_cursor", None)
        finally:
            if should_close and resolved_client is not None:
                await resolved_client.aclose()

        now = self._clock()
        processed: list[Order] = []

        async with self._session_factory() as session:
            for remote in remote_orders:
                fp_order_id = str(remote.order_id or "").strip()
                if not fp_order_id:
                    continue
                payout_minor = _to_minor(remote.seller_payout or 0)
                status = str(remote.status or "unknown").strip().lower()
                matched = _match_lot(remote, lots)
                exact = matched is not None and (bool(remote.lot_id) or
                    _normalize_title(remote.title) == _normalize_title(matched.title))
                paid = _to_minor(remote.buyer_paid) if remote.buyer_paid is not None else None
                eligible = bool(exact and matched.lot_id in deliverable and remote.quantity >= 1
                                and remote.buyer_username and status == "paid" and payout_minor > 0
                                and (paid is None or paid >= payout_minor))

                existing = (
                    await session.execute(
                        select(Order).where(
                            Order.account_id == account_id,
                            Order.fp_order_id == fp_order_id,
                        )
                    )
                ).scalar_one_or_none()

                from app.funpay.knowledge import alert, blocked
                denied = await blocked(session, account_id, remote.buyer_username)
                if denied:
                    if existing:
                        existing.needs_human = True
                    eligible = False
                    if existing is None:
                        await alert(session, account_id, remote.buyer_username, "#" + fp_order_id)
                rating = getattr(remote, "review_rating", None)
                draft = None
                if account.review_guard and rating and (not existing or existing.review_rating != rating):
                    draft = ("Спасибо за отзыв! Рады, что всё понравилось." if rating >= 4 else
                             "Спасибо за обратную связь. Сожалею о трудностях. Давайте проверим детали в чате заказа.")
                    session.add(ActivityLog(account_id=account_id, event_type="review",
                        level="CRITICAL" if rating < 4 else "INFO",
                        message=f"Заказ #{fp_order_id} · {rating}★ · {draft}"))
                    if existing:
                        existing.review_rating, existing.review_draft = rating, draft
                if existing is None:
                    cost = (
                        int(matched.cost_price)
                        if matched is not None and matched.cost_price is not None
                        else None
                    )
                    if cost is not None:
                        cost *= remote.quantity
                    net_profit = payout_minor - cost if cost is not None else None
                    db_order = Order(
                        account_id=account_id,
                        fp_order_id=fp_order_id,
                        created_at=order_time(remote.date_text, now),
                        buyer_id=remote.buyer_id, checked_at=now, lot_verified=exact,
                        paid_at=now if status == "paid" else None,
                        buyer_paid=paid,
                        quantity=remote.quantity,
                        delivery_pending=eligible, needs_human=denied, review_rating=rating if draft else None, review_draft=draft,
                        title=remote.title,
                        lot_id=matched.lot_id if matched is not None else None,
                        buyer_username=remote.buyer_username,
                        seller_payout=payout_minor,
                        cost_snapshot=cost,
                        net_profit=net_profit,
                        status=status,
                        completed_at=now if status in COMPLETED_STATUSES else None,
                    )
                    session.add(db_order)
                    await session.flush()
                    session.add(
                        ActivityLog(
                            account_id=account_id,
                            level="INFO",
                            event_type="order_new",
                            message=f"Новый заказ #{fp_order_id}: {remote.title}",
                            external_event_id=fp_order_id,
                            status=status,
                            details={
                                "fp_order_id": fp_order_id,
                                "buyer_username": remote.buyer_username,
                                "seller_payout": payout_minor,
                                "cost_snapshot": cost,
                                "net_profit": net_profit,
                                "lot_id": db_order.lot_id,
                            },
                            is_read=False,
                        )
                    )
                    processed.append(db_order)
                    continue

                if existing.buyer_id and remote.buyer_id and existing.buyer_id != remote.buyer_id:
                    # Do not transfer a historical order to a different customer.
                    existing.delivery_pending = False
                    existing.checked_at = None
                    continue
                existing.checked_at = now
                if remote.buyer_id and not existing.buyer_id:
                    existing.buyer_id = remote.buyer_id
                old_status = str(existing.status or "").lower()
                status_changed = old_status != status
                payout_changed = existing.seller_payout != payout_minor
                had_cost = existing.cost_snapshot is not None

                # The offer or buyer can be missing until payment. Only conflicting
                # known values invalidate the pending automatic delivery.
                first_payment = (status == "paid" and old_status in {"unknown", "pending", "created"}
                                 and existing.paid_at is None)
                if paid is not None:
                    existing.buyer_paid = paid
                if status_changed:
                    existing.status = status
                    if first_payment:
                        existing.paid_at = now
                        existing.delivery_pending = eligible and existing.quantity == remote.quantity
                        existing.quantity = remote.quantity
                    else:
                        existing.delivery_pending = False
                if existing.delivery_pending and (
                    not eligible or existing.quantity != remote.quantity or existing.lot_id not in (None, matched.lot_id)
                    or (existing.buyer_username and existing.buyer_username != remote.buyer_username)
                ):
                    existing.delivery_pending = False
                if payout_changed:
                    existing.seller_payout = payout_minor
                if remote.buyer_username and existing.buyer_username != remote.buyer_username:
                    existing.buyer_username = remote.buyer_username
                if remote.title and existing.title != remote.title:
                    existing.title = remote.title
                if existing.lot_id is None and matched is not None:
                    existing.lot_id = matched.lot_id
                if remote.lot_id or remote.title:
                    existing.lot_verified = bool(exact and matched.lot_id == existing.lot_id)
                if not had_cost or first_payment:
                    cost = matched.cost_price if matched and existing.lot_id == matched.lot_id else None
                    existing.cost_snapshot = cost * existing.quantity if cost is not None else None
                # Себестоимость в уже учтённом заказе не переписываем — сохраняем историю.
                if first_payment or payout_changed or not had_cost or existing.net_profit is None:
                    existing.net_profit = (existing.seller_payout - existing.cost_snapshot
                                           if existing.cost_snapshot is not None else None)
                if status_changed:
                    if status in COMPLETED_STATUSES and existing.completed_at is None:
                        existing.completed_at = now
                    session.add(
                        ActivityLog(
                            account_id=account_id,
                            level="INFO",
                            event_type="order_status_changed",
                            message=(
                                f"Статус заказа #{fp_order_id} изменён: "
                                f"{old_status} → {status}"
                            ),
                            external_event_id=f"{fp_order_id}:{status}",
                            status=status,
                            details={
                                "fp_order_id": fp_order_id,
                                "old_status": old_status,
                                "new_status": status,
                            },
                            is_read=False,
                        )
                    )
                processed.append(existing)

            await session.commit()

        if isinstance(next_cursor, str):
            self._cursors[account_id] = next_cursor
        else:
            self._cursors.pop(account_id, None)
        return processed

    async def sync_sales_orders(
        self, account_id: int, *, client=None, limit: int = 1000000
    ) -> list[Order]:
        return await self.sync_orders(account_id, client=client, limit=limit)

    async def get_summary(
        self,
        account_id: int,
        period: str = "today",
        *,
        top_limit: int = 5,
    ) -> ProfitSummary:
        canonical = _canonical_period(period)
        now = _as_utc(self._clock())
        assert now is not None
        zone = shop_timezone()
        local_today = now.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
        duration = {"today": 1, "7d": 7, "30d": 30}.get(canonical)
        statement = select(Order).where(Order.account_id == account_id, Order.created_at <= now)
        if duration:
            start = local_today - timedelta(days=duration - 1)
            statement = statement.where(Order.created_at >= start.astimezone(timezone.utc))

        async with self._session_factory() as session:
            orders = (await session.scalars(statement.order_by(Order.id))).all()
            lot_titles = dict(
                (
                    await session.execute(
                        select(Lot.id, Lot.title).where(Lot.account_id == account_id)
                    )
                ).all()
            )

        revenue = 0
        total_cost = 0
        net_profit = 0
        missing = known_revenue = 0
        paid_orders = 0
        top: dict[Any, dict[str, Any]] = {}
        days: dict[str, dict] = {}

        for order in orders:
            status = str(order.status or "").strip().lower()
            if status not in REVENUE_STATUSES:
                continue
            created_at = _as_utc(order.created_at)
            if created_at is None:
                continue

            payout = int(order.seller_payout or 0)
            cost = int(order.cost_snapshot or 0)
            if order.cost_snapshot is None:
                missing += 1
            else:
                known_revenue += payout
            profit = order_profit(order) or 0
            day = created_at.astimezone(zone).date().isoformat()
            totals = days.setdefault(day, {"date": day, "net_profit": 0, "revenue": 0, "orders_count": 0})
            totals["net_profit"] += profit
            totals["revenue"] += payout
            totals["orders_count"] += 1
            revenue += payout
            total_cost += cost
            net_profit += profit
            paid_orders += 1

            if order.lot_id is not None:
                key: Any = ("lot", int(order.lot_id))
                title = str(
                    lot_titles.get(order.lot_id)
                    or order.title
                    or f"Лот #{order.lot_id}"
                )
                lot_id: int | None = int(order.lot_id)
            else:
                title = str(order.title or "Без привязки к лоту")
                key = ("title", _normalize_title(title))
                lot_id = None
            bucket = top.get(key)
            if bucket is None:
                bucket = {
                    "lot_id": lot_id,
                    "title": title,
                    "orders_count": 0,
                    "revenue": 0,
                    "total_cost": 0,
                    "net_profit": 0,
                }
                top[key] = bucket
            bucket["orders_count"] += 1
            bucket["revenue"] += payout
            bucket["total_cost"] += cost
            bucket["net_profit"] += profit

        top_items = sorted(
            top.values(),
            key=lambda item: (-int(item["net_profit"]), -int(item["revenue"]), str(item["title"])),
        )
        if top_limit is not None and top_limit >= 0:
            top_items = top_items[:top_limit]
        top_lots = [TopLotProfit(**item) for item in top_items]

        margin = (net_profit / known_revenue * 100.0) if known_revenue > 0 else 0.0
        if duration is None:
            first = datetime.fromisoformat(min(days)).date() if days else local_today.date()
            duration = (local_today.date() - first).days + 1
        return ProfitSummary(
            period=canonical,
            account_id=account_id,
            revenue=revenue,
            total_cost=total_cost,
            net_profit=net_profit,
            paid_orders_count=paid_orders, orders_missing_cost=missing,
            average_margin_percent=margin,
            top_lots=top_lots,
            daily=[days[date] for date in sorted(days)],
            forecast_30d=round(net_profit * 30 / duration),
        )

    async def get_profit_summary(
        self,
        account_id: int,
        period: str = "today",
        *,
        top_limit: int = 5,
    ) -> ProfitSummary:
        return await self.get_summary(account_id, period=period, top_limit=top_limit)

    async def get_all_summaries(
        self, account_id: int, *, top_limit: int = 5
    ) -> dict[str, ProfitSummary]:
        result: dict[str, ProfitSummary] = {}
        for period in ("today", "7d", "30d", "all"):
            result[period] = await self.get_summary(
                account_id, period=period, top_limit=top_limit
            )
        return result
