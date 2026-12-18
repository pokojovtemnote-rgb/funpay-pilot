from __future__ import annotations

import inspect
from statistics import median
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Awaitable, Callable

from sqlalchemy import select

from app.core.models import ActivityLog, FpAccount, Lot, PriceRule, utcnow
from app.funpay.client_factory import build_client_for_account
from app.funpay.exceptions import FunPayAuthError, FunPayError, FunPayRateLimitError
from app.funpay.parsers import FunPayLot

ClientProvider = Callable[[FpAccount], Any | Awaitable[Any]]


@dataclass(frozen=True, slots=True)
class RepriceDecision:
    account_id: int
    lot_id: int
    fp_lot_id: str
    subcategory_id: str
    old_price: int
    new_price: int | None
    action: str
    reason: str
    competitor_price: int | None = None
    applied: bool = False


@dataclass(frozen=True, slots=True)
class _RuleSnapshot:
    dry_run: bool
    rule_id: int
    lot_id: int
    fp_lot_id: str
    subcategory_id: str
    title: str
    current_price: int
    cost_price: int | None
    min_price: int | None
    max_price: int | None
    step_rub: int | None
    step_percent: Any
    include_keywords: list[str]
    exclude_keywords: list[str]
    competitor_whitelist: list[str]
    floor_strategy: str
    only_online: bool
    min_change_interval_sec: int
    last_repriced_at: datetime | None
    ignore_dumpers_percent: float
    target_position: int
    marketplace_fee_percent: float | None = None
    withdrawal_fee_percent: float = 0
    min_profit_rub: float = 0
    multiplier: Decimal = Decimal(1)


def _normalize(value: Any) -> str:
    return " ".join(str(value or "").casefold().replace("ё", "е").split())


def _normalize_keywords(values: Any) -> list[str]:
    if not isinstance(values, (list, tuple)):
        return []
    result: list[str] = []
    for value in values:
        normalized = _normalize(value)
        if normalized:
            result.append(normalized)
    return result


def _to_minor(rubles: Any) -> int:
    return int(
        (Decimal(str(rubles)) * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )


def _format_rubles(minor: int) -> str:
    return f"{Decimal(minor) / Decimal(100):.2f}"


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class RepricerService:
    def __init__(
        self,
        session_factory,
        client=None,
        *,
        client_provider: ClientProvider | None = None,
        clock: Callable[[], datetime] = utcnow,
        min_change_interval_sec: int | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._client = client
        self._client_provider = client_provider
        self._clock = clock
        self._default_min_change_interval = min_change_interval_sec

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

    async def _write_log(
        self,
        account_id: int,
        *,
        level: str,
        event_type: str,
        message: str,
        details: dict[str, Any] | None = None,
        is_read: bool = False,
    ) -> None:
        async with self._session_factory() as session:
            session.add(
                ActivityLog(
                    account_id=account_id,
                    level=level,
                    event_type=event_type,
                    message=message,
                    details=details or {},
                    is_read=is_read,
                )
            )
            await session.commit()

    async def run_account_cycle(
        self,
        account_id: int,
        *,
        dry_run: bool = False,
        client=None,
    ) -> list[RepriceDecision]:
        async with self._session_factory() as session:
            account = await session.get(FpAccount, account_id)
            if account is None:
                return []
            rows = (
                await session.execute(
                    select(PriceRule, Lot)
                    .join(Lot, PriceRule.lot_id == Lot.id)
                    .where(
                        Lot.account_id == account_id,
                        Lot.is_active.is_(True),
                        PriceRule.enabled.is_(True),
                    )
                    .order_by(PriceRule.id)
                )
            ).all()
            snapshots = [
                _RuleSnapshot(
                    dry_run=rule.dry_run,
                    rule_id=rule.id,
                    lot_id=lot.id,
                    fp_lot_id=str(lot.fp_lot_id),
                    subcategory_id=str(lot.subcategory_id),
                    title=lot.title,
                    current_price=int(lot.current_price),
                    cost_price=lot.cost_price,
                    min_price=rule.min_price,
                    max_price=rule.max_price,
                    step_rub=rule.step_rub,
                    step_percent=rule.step_percent,
                    include_keywords=list(rule.include_keywords or []),
                    exclude_keywords=list(rule.exclude_keywords or []),
                    competitor_whitelist=list(rule.competitor_whitelist or []),
                    floor_strategy=rule.floor_strategy or "hold_min",
                    only_online=bool(rule.only_online),
                    min_change_interval_sec=int(rule.min_change_interval_sec or 0),
                    last_repriced_at=rule.last_repriced_at,
                    ignore_dumpers_percent=rule.ignore_dumpers_percent,
                    target_position=rule.target_position,
                    marketplace_fee_percent=rule.marketplace_fee_percent,
                    withdrawal_fee_percent=rule.withdrawal_fee_percent,
                    min_profit_rub=rule.min_profit_rub,
                )
                for rule, lot in rows
            ]
            if not snapshots:
                return []
            fp_user_id = str(account.fp_user_id) if account.fp_user_id else ""
            fp_username = str(account.fp_username or "")

        resolved_client, should_close = await self._resolve_client(account, client)
        decisions: list[RepriceDecision] = []
        now = self._clock()

        try:
            groups: dict[str, list[_RuleSnapshot]] = {}
            for snapshot in snapshots:
                groups.setdefault(snapshot.subcategory_id, []).append(snapshot)

            for subcategory_id, group in groups.items():
                try:
                    subcategory_int = int(str(subcategory_id).strip())
                    if subcategory_int <= 0:
                        raise ValueError("subcategory id must be positive")
                except (TypeError, ValueError):
                    await self._write_log(
                        account_id,
                        level="ERROR",
                        event_type="repricer_error",
                        message="Некорректный идентификатор подкатегории у правила",
                        details={"subcategory_id": str(subcategory_id)},
                    )
                    continue

                try:
                    competitors = await resolved_client.get_subcategory_lots(subcategory_int)
                except (FunPayAuthError, FunPayRateLimitError):
                    raise
                except FunPayError as exc:
                    await self._write_log(
                        account_id,
                        level="ERROR",
                        event_type="repricer_error",
                        message=(
                            "Не удалось получить список лотов подкатегории "
                            f"{subcategory_int}: {exc.__class__.__name__}"
                        ),
                        details={
                            "subcategory_id": subcategory_int,
                            "error_type": exc.__class__.__name__,
                        },
                    )
                    continue
                except Exception as exc:  # noqa: BLE001 - ошибка сети/парсинга не должна ронять цикл целиком
                    await self._write_log(
                        account_id,
                        level="ERROR",
                        event_type="repricer_error",
                        message=(
                            "Ошибка получения лотов подкатегории "
                            f"{subcategory_int}: {exc.__class__.__name__}"
                        ),
                        details={
                            "subcategory_id": subcategory_int,
                            "error_type": exc.__class__.__name__,
                        },
                    )
                    continue

                # Legacy adapters supply prices in payout units. FunPay needs a live anchor.
                factor = None
                payouts = {}
                live_prices = hasattr(type(resolved_client), "offer_price")
                if live_prices:
                    for entry in group:
                        own = next((x for x in competitors if str(x.lot_id) == entry.fp_lot_id), None)
                        if own and own.price > 0:
                            payout = Decimal(str(await resolved_client.offer_price(entry.fp_lot_id)))
                            payouts[entry.fp_lot_id] = payout
                            if payout > 0 and Decimal(str(own.price)) >= payout:
                                factor = Decimal(str(own.price)) / payout
                                break
                else:
                    factor = Decimal(1)
                for snapshot in group:
                    if live_prices:
                        current = payouts.get(snapshot.fp_lot_id)
                        if current is None:
                            current = await resolved_client.offer_price(snapshot.fp_lot_id)
                        snapshot = replace(snapshot, current_price=_to_minor(current),
                                           multiplier=factor or Decimal(0))
                    decisions.append(
                        self._decide(
                            account_id,
                            snapshot,
                            competitors,
                            fp_user_id=fp_user_id,
                            fp_username=fp_username,
                            now=now,
                            dry_run=dry_run or snapshot.dry_run,
                        )
                    )

            original = {s.lot_id: s for s in snapshots}
            for index, decision in enumerate(decisions):
                if decision.action == "dry_run":
                    await self._write_log(
                        account_id,
                        level="INFO",
                        event_type="repricer_dry_run",
                        message=(
                            f"Dry-run: цена лота {decision.fp_lot_id} "
                            f"{_format_rubles(decision.old_price)} → "
                            f"{_format_rubles(decision.new_price or 0)} ₽ "
                            f"({decision.reason})"
                        ),
                        details={
                            "lot_id": decision.lot_id,
                            "fp_lot_id": decision.fp_lot_id,
                            "old_price": decision.old_price,
                            "new_price": decision.new_price,
                            "competitor_price": decision.competitor_price,
                            "reason": decision.reason,
                            "dry_run": True,
                        },
                    )
                    continue
                if decision.action != "update":
                    continue

                # Перепроверяем актуальное состояние перед сетевым запросом.
                async with self._session_factory() as session:
                    lot = await session.get(Lot, decision.lot_id)
                    rule = await session.get(PriceRule, snapshot_rule_id(decisions, decision, snapshots))
                    if (
                        lot is None
                        or rule is None
                        or not lot.is_active
                        or not rule.enabled
                        or rule.dry_run
                        or int(lot.current_price) != original[lot.id].current_price
                        or lot.cost_price != original[lot.id].cost_price
                    ):
                        continue

                try:
                    await resolved_client.update_lot_price(
                        int(decision.fp_lot_id),
                        decision.new_price / 100 if decision.new_price is not None else 0,
                    )
                except (FunPayAuthError, FunPayRateLimitError):
                    raise
                except FunPayError as exc:
                    await self._write_log(
                        account_id,
                        level="ERROR",
                        event_type="repricer_error",
                        message=(
                            f"Не удалось обновить цену лота {decision.fp_lot_id}: "
                            f"{exc.__class__.__name__}"
                        ),
                        details={
                            "lot_id": decision.lot_id,
                            "fp_lot_id": decision.fp_lot_id,
                            "new_price": decision.new_price,
                            "error_type": exc.__class__.__name__,
                        },
                    )
                    continue

                async with self._session_factory() as session:
                    lot = await session.get(Lot, decision.lot_id)
                    rule = await session.get(
                        PriceRule, snapshot_rule_id(decisions, decision, snapshots)
                    )
                    if lot is not None and decision.new_price is not None:
                        lot.current_price = decision.new_price
                        lot.observed_at = now
                    if rule is not None:
                        rule.last_repriced_at = now
                        rule.last_price = decision.new_price
                        rule.last_reason = decision.reason
                    session.add(
                        ActivityLog(
                            account_id=account_id,
                            level="INFO",
                            event_type="repricer_price_changed",
                            message=(
                                f"Цена лота {decision.fp_lot_id} изменена: "
                                f"{_format_rubles(decision.old_price)} → "
                                f"{_format_rubles(decision.new_price or 0)} ₽ "
                                f"({decision.reason})"
                            ),
                            details={
                                "lot_id": decision.lot_id,
                                "fp_lot_id": decision.fp_lot_id,
                                "old_price": decision.old_price,
                                "new_price": decision.new_price,
                                "competitor_price": decision.competitor_price,
                                "reason": decision.reason,
                                "dry_run": False,
                            },
                            is_read=False,
                        )
                    )
                    await session.commit()
                    decisions[index] = replace(decision, applied=True)
        finally:
            if should_close and resolved_client is not None:
                await resolved_client.aclose()

        return decisions

    async def run_cycle(
        self,
        account_id: int,
        *,
        dry_run: bool = False,
        client=None,
    ) -> list[RepriceDecision]:
        return await self.run_account_cycle(account_id, dry_run=dry_run, client=client)

    async def process_account(
        self,
        account_id: int,
        *,
        dry_run: bool = False,
        client=None,
    ) -> list[RepriceDecision]:
        return await self.run_account_cycle(account_id, dry_run=dry_run, client=client)

    async def run_all(self, *, dry_run: bool = False) -> list[RepriceDecision]:
        async with self._session_factory() as session:
            account_ids = list(
                (
                    await session.execute(
                        select(FpAccount.id).where(FpAccount.is_active.is_(True)).order_by(FpAccount.id)
                    )
                ).scalars()
            )
        all_decisions: list[RepriceDecision] = []
        for account_id in account_ids:
            all_decisions.extend(
                await self.run_account_cycle(int(account_id), dry_run=dry_run)
            )
        return all_decisions

    def _decide(
        self,
        account_id: int,
        snapshot: _RuleSnapshot,
        competitors: list[FunPayLot],
        *,
        fp_user_id: str,
        fp_username: str,
        now: datetime,
        dry_run: bool,
    ) -> RepriceDecision:
        base = dict(
            account_id=account_id,
            lot_id=snapshot.lot_id,
            fp_lot_id=snapshot.fp_lot_id,
            subcategory_id=snapshot.subcategory_id,
            old_price=snapshot.current_price,
        )

        prices = self._ranked_prices(
            snapshot, competitors, fp_user_id=fp_user_id, fp_username=fp_username
        )
        rank = snapshot.target_position
        if rank not in (1, 2, 3) or len(prices) < rank:
            return RepriceDecision(
                **base,
                new_price=None,
                action="skip",
                reason="no_competitors",
                competitor_price=None,
            )

        competitor_min = prices[rank - 1]
        factor = (1 + Decimal(str(snapshot.marketplace_fee_percent)) / 100
                  if snapshot.marketplace_fee_percent is not None else snapshot.multiplier)
        keep = 1 - Decimal(str(snapshot.withdrawal_fee_percent)) / 100
        if factor < 1 or keep <= 0 or (snapshot.min_profit_rub and snapshot.cost_price is None):
            return RepriceDecision(**base, action="skip", new_price=None,
                                   reason="unknown_basis", competitor_price=competitor_min)
        from math import ceil
        floor = max(
            int(snapshot.min_price) if snapshot.min_price is not None else 0,
            ceil(((snapshot.cost_price or 0) + _to_minor(snapshot.min_profit_rub)) / keep),
        )
        max_price = int(snapshot.max_price) if snapshot.max_price is not None else None
        if floor <= 0 or (max_price is not None and (max_price < floor or max_price <= 0)):
            return RepriceDecision(
                **base,
                new_price=None,
                action="skip",
                reason="invalid_range",
                competitor_price=competitor_min,
            )

        strategy = (snapshot.floor_strategy or "hold_min").strip().lower()
        if strategy not in {"hold_min", "reset_max"}:
            return RepriceDecision(
                **base,
                new_price=None,
                action="skip",
                reason="invalid_strategy",
                competitor_price=competitor_min,
            )

        if competitor_min < floor * factor:
            if strategy == "reset_max":
                target = max_price if max_price is not None else floor
                reason = "floor_reset_max"
            else:
                target = floor
                reason = "floor_hold_min"
        else:
            step_target, step_error = self._apply_step(competitor_min, snapshot)
            if step_error:
                return RepriceDecision(
                    **base,
                    new_price=None,
                    action="skip",
                    reason=step_error,
                    competitor_price=competitor_min,
                )
            assert step_target is not None
            step_target = int(min(competitor_min - 1, step_target) / factor)
            if step_target < floor:
                target = floor
                reason = "clamped_min"
            elif max_price is not None and step_target > max_price:
                target = max_price
                reason = "clamped_max"
            else:
                target = step_target
                reason = "undercut"

        # Never undercut the preceding position if the configured step is too big.
        if rank > 1:
            previous = prices[rank - 2]
            target = max(target, ceil((previous + 1) / factor))
            if target * factor >= competitor_min or (max_price is not None and target > max_price):
                return RepriceDecision(**base, action="skip", new_price=None,
                                       reason="position_unavailable", competitor_price=competitor_min)

        if target <= 0 or target < floor or (max_price is not None and target > max_price):
            return RepriceDecision(
                **base,
                new_price=None,
                action="skip",
                reason="invalid_range",
                competitor_price=competitor_min,
            )

        if abs(Decimal(target) - Decimal(snapshot.current_price)) < Decimal("1"):
            return RepriceDecision(
                **base,
                new_price=None,
                action="skip",
                reason="unchanged",
                competitor_price=competitor_min,
            )

        interval = (
            self._default_min_change_interval
            if self._default_min_change_interval is not None
            else snapshot.min_change_interval_sec
        )
        if interval and interval > 0 and snapshot.last_repriced_at is not None:
            last = _as_utc(snapshot.last_repriced_at)
            assert last is not None
            if (now - last).total_seconds() < interval:
                return RepriceDecision(
                    **base,
                    new_price=None,
                    action="skip",
                    reason="cooldown",
                    competitor_price=competitor_min,
                )

        action = "dry_run" if dry_run else "update"
        return RepriceDecision(
            **base,
            new_price=target,
            action=action,
            reason=reason,
            competitor_price=competitor_min,
        )

    @staticmethod
    def _apply_step(competitor_min: int, snapshot: _RuleSnapshot) -> tuple[int | None, str | None]:
        if snapshot.step_rub is not None:
            step_rub = int(snapshot.step_rub)
            if step_rub < 0:
                return None, "invalid_step"
            if step_rub > 0:
                return competitor_min - step_rub, None
        if snapshot.step_percent is not None:
            try:
                percent = Decimal(str(snapshot.step_percent))
            except Exception:  # noqa: BLE001
                return None, "invalid_step"
            if percent <= 0 or percent >= 100:
                return None, "invalid_step"
            target = (
                Decimal(competitor_min) * (Decimal(1) - percent / Decimal(100))
            ).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            return int(target), None
        return None, "invalid_step"

    @staticmethod
    def _ranked_prices(
        snapshot: _RuleSnapshot,
        competitors: list[FunPayLot],
        *,
        fp_user_id: str,
        fp_username: str,
    ) -> list[int]:
        include = _normalize_keywords(snapshot.include_keywords)
        exclude = _normalize_keywords(snapshot.exclude_keywords)
        whitelist = set(_normalize_keywords(snapshot.competitor_whitelist))
        own_username = _normalize(fp_username)
        own_user_id = str(fp_user_id or "").strip()

        prices: dict[str, int] = {}
        for lot in competitors:
            lot_id = str(lot.lot_id or "").strip()
            if not lot_id or lot_id == snapshot.fp_lot_id:
                continue
            seller_id = str(lot.seller_id or "").strip()
            seller_username = _normalize(lot.seller_username)
            if own_user_id and seller_id and seller_id == own_user_id:
                continue
            if own_username and seller_username and seller_username == own_username:
                continue
            if snapshot.only_online and not lot.is_online:
                continue
            if whitelist and not (
                seller_username in whitelist or seller_id.casefold() in whitelist
            ):
                continue
            title = _normalize(lot.title)
            if include and not all(keyword in title for keyword in include):
                continue
            if exclude and any(keyword in title for keyword in exclude):
                continue
            try:
                price_minor = _to_minor(lot.price)
            except Exception:  # noqa: BLE001
                continue
            if price_minor <= 0:
                continue
            prices[lot_id] = price_minor

        ranked = sorted(prices.values())
        if not ranked or snapshot.ignore_dumpers_percent <= 0:
            return ranked
        reference = Decimal(str(median(ranked)))
        threshold = reference * (100 - Decimal(str(snapshot.ignore_dumpers_percent))) / 100
        return [price for price in ranked if price >= threshold]


def snapshot_rule_id(
    decisions: list[RepriceDecision],
    decision: RepriceDecision,
    snapshots: list[_RuleSnapshot],
) -> int:
    # The decision carries lot_id; rules are unique per lot in the MVP schema.
    for snapshot in snapshots:
        if snapshot.lot_id == decision.lot_id:
            return snapshot.rule_id
    raise LookupError("Price rule snapshot not found")
