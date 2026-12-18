"""Однократная выдача и напоминания только по свежим оплаченным заказам."""

from __future__ import annotations

import hmac
from datetime import timedelta
from string import Formatter

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.sqlite import insert

from app.core.config import get_settings
from app.core.models import ActivityLog, ChatMessage, ChatThread, FpAccount, Lot, Order, StockItem, utcnow
from app.core.security import decrypt_secret, encrypt_secret
from app.funpay.exceptions import FunPayAuthError, FunPayRateLimitError


DELIVERED_ITEM = "[товар выдан]"


def validate_template(value: str) -> str:
    """Не допускаем доступ к атрибутам, форматам и скрытым подстановкам."""
    count = 0
    for _, name, spec, conversion in Formatter().parse(value):
        if name is None:
            continue
        if name not in {"item", "buyer", "order_id"} or spec or conversion:
            raise ValueError("Допустимы только {item}, {buyer}, {order_id}")
        count += int(name == "item")
    if count != 1:
        raise ValueError("Вставьте {item} в шаблон ровно один раз")
    return value


def available_items(lot_id: int):
    return select(StockItem.id).where(
        StockItem.lot_id == lot_id, StockItem.order_id.is_(None), StockItem.is_sold.is_(False)
    )


async def stock_secrets(session, account_id: int) -> list[str]:
    """Для удаления из синхронизированной переписки выданных товаров и резервов."""
    contents = await session.scalars(
        select(StockItem.content).join(Lot, StockItem.lot_id == Lot.id).where(
            Lot.account_id == account_id,
            or_(StockItem.order_id.is_not(None), StockItem.is_sold.is_(True)),
        )
    )
    return sorted((decrypt_secret(value) for value in contents), key=len, reverse=True)


async def check_stock(session, lot: Lot) -> int:
    count = await session.scalar(select(func.count()).select_from(available_items(lot.id).subquery()))
    if lot.is_active and count < 3:
        session.add(ActivityLog(
            account_id=lot.account_id, event_type="stock_low", level="WARNING",
            message=f"Лот #{lot.fp_lot_id}. Доступно товаров на складе — {count}",
            details={"lot_id": lot.id, "available": count},
        ))
    return count


async def stock_bulk(session, lot: Lot, lines: list[str]) -> dict:
    # Одинаковый товар не выдаётся дважды, даже при повторном импорте в другой лот.
    # Не сохраняем открытый хеш, пригодный для перебора коротких значений.
    secret = get_settings().app_secret_key.encode()
    rows = []
    for line in dict.fromkeys(lines):
        fingerprint = hmac.digest(secret, f"stock:{lot.account_id}:{line}".encode(), "sha256")
        rows.append(dict(
            lot_id=lot.id, content=encrypt_secret(line), fingerprint=fingerprint.hex()
        ))
    result = await session.execute(
        insert(StockItem).on_conflict_do_nothing(index_elements=["fingerprint"])
        .returning(StockItem.id), rows,
    )
    added = len(result.scalars().all())
    available = await check_stock(session, lot)
    await session.commit()
    return {"added": added, "duplicates": len(lines) - added, "available": available}


class DeliveryService:
    def __init__(self, session_factory, *, clock=utcnow, dry_run=True):
        self.dry_run = dry_run
        self.sessions = session_factory
        self.clock = clock

    async def process_orders(self, account_id: int, *, client, order_ids: list[int]) -> None:
        if not order_ids:
            return
        async with self.sessions() as db:
            account = await db.get(FpAccount, account_id)
            if not account or not account.is_active:
                return
            due = [Order.delivery_pending.is_(True)]
            if account.nudge_hours:
                due.append(
                    Order.nudge_sent_at.is_(None)
                    & (Order.paid_at <= self.clock() - timedelta(hours=account.nudge_hours))
                )
            orders = (await db.scalars(select(Order).where(
                Order.id.in_(order_ids), Order.account_id == account_id, Order.status == "paid",
                or_(*due),
            ).order_by(Order.id))).all()
        for order in orders:
            await self._process(order, client)

    async def _defer(self, db, order: Order, reason: str, message: str) -> None:
        """Помечаем причину один раз, до следующего опроса оставляем заказ в очереди."""
        await db.execute(update(Order).where(Order.id == order.id).values(delivery_pending=True))
        await db.execute(insert(ActivityLog).values(
            account_id=order.account_id, event_type=reason, level="WARNING",
            message=f"Заказ #{order.fp_order_id}. {message}", external_event_id=str(order.id),
        ).on_conflict_do_nothing())
        await db.commit()

    async def _process(self, order: Order, client) -> None:
        delivery = order.delivery_pending
        kind = "delivery" if delivery else "nudge"
        if not order.buyer_username:
            return
        async with self.sessions() as db:
            # Захватываем право обработки заказа до выбора ключа. При пропуске
            # без commit транзакция откатывается, включая этот захват.
            claim = update(Order).where(
                Order.id == order.id, Order.account_id == order.account_id,
                Order.status == "paid", Order.delivery_pending == delivery,
                Order.buyer_username == order.buyer_username, Order.lot_id == order.lot_id,
            )
            if delivery:
                claim = claim.where(Order.quantity == order.quantity, Order.quantity > 0).values(delivery_pending=False)
            else:
                claim = claim.where(Order.nudge_sent_at.is_(None)).values(nudge_sent_at=self.clock())
            if not (await db.execute(claim)).rowcount:
                return
            from app.funpay.knowledge import blocked
            if await blocked(db, order.account_id, order.buyer_username):
                return
            account = await db.get(FpAccount, order.account_id)
            if not account or not account.is_active:
                return
            threads = (await db.scalars(select(ChatThread).where(
                ChatThread.account_id == order.account_id,
                ChatThread.buyer_username == order.buyer_username,
                ChatThread.is_active.is_(True),
            ).limit(2))).all()
            if (len(threads) != 1 or threads[0].needs_human
                    or (order.buyer_id and threads[0].buyer_id and order.buyer_id != threads[0].buyer_id)):
                if delivery:
                    await self._defer(db, order, "delivery_wait_chat",
                                      "Выдача отложена. Проверьте диалог с покупателем.")
                return
            thread = threads[0]
            lot = await db.get(Lot, order.lot_id) if order.lot_id is not None else None
            if lot and lot.account_id != order.account_id:
                return
            previous = await db.scalar(select(StockItem).where(StockItem.order_id == order.id))
            if delivery:
                if previous or not lot or not lot.is_active or not lot.auto_delivery_enabled:
                    return
                items = list(await db.scalars(select(StockItem).where(
                    StockItem.id.in_(available_items(lot.id))
                ).order_by(StockItem.id).limit(order.quantity)))
                if len(items) < order.quantity:
                    thread.needs_human = True
                    await db.execute(update(Order).where(Order.id == order.id).values(needs_human=True))
                    await self._defer(db, order, "stock_empty",
                                      f"Недостаточно товара: нужно {order.quantity}, в наличии {len(items)}")
                    return
                template = validate_template(lot.delivery_template)
                fields = {"buyer": order.buyer_username, "order_id": order.fp_order_id}
                display_text = template.format(item="\n".join([DELIVERED_ITEM] * order.quantity), **fields)
                text = template.format(item="\n".join(decrypt_secret(i.content) for i in items), **fields)
                for item in items:
                    item.order_id = order.id
                await db.flush()
                await check_stock(db, lot)
            else:
                if not account.nudge_hours or (previous and not previous.is_sold):
                    return
                sold = await db.scalar(select(func.count()).select_from(StockItem).where(
                    StockItem.order_id == order.id, StockItem.is_sold.is_(True)))
                if sold != order.quantity:
                    return
                display_text = text = (
                    f"Здравствуйте! Если вы уже получили и проверили товар по заказу "
                    f"#{order.fp_order_id}, пожалуйста, подтвердите выполнение в FunPay. "
                    "Если есть вопросы, напишите мне."
                )
            # Независимо от сетевого результата резерв не освобождается автоматически.
            await db.commit()

        try:
            await client.send_chat_message(thread.chat_id, text, node=thread.node)
        except Exception as exc:
            async with self.sessions() as db:
                db.add(ActivityLog(
                    account_id=order.account_id, level="ERROR", event_type=f"{kind}_uncertain",
                    message=f"Проверьте чат заказа #{order.fp_order_id}. Отправка не подтверждена, "
                            "автоматического повтора не будет.",
                ))
                await db.commit()
            if isinstance(exc, (FunPayAuthError, FunPayRateLimitError)):
                raise
            return

        async with self.sessions() as db:
            now = self.clock()
            # Register a masked local message, so the subsequent chat import can
            # identify this as an automated echo, not a seller taking over.
            db.add(ChatMessage(
                account_id=order.account_id, thread_id=thread.id,
                fp_message_id=f"auto-{order.account_id}-{kind}-{order.id}",
                author_username=account.fp_username, author_id=account.fp_user_id,
                text=display_text, direction="outgoing", is_incoming=False,
                is_automatic=True, is_read=True, auto_reply_processed=True, sent_at=now,
            ))
            await db.execute(update(ChatThread).where(
                ChatThread.id == thread.id, ChatThread.last_message_at == thread.last_message_at,
            ).values(last_message_text=display_text, last_message_at=now))
            if delivery:
                await db.execute(update(StockItem).where(StockItem.order_id == order.id).values(
                    is_sold=True, sold_at=now,
                ))
            action = "Товар выдан" if delivery else "Напоминание отправлено"
            db.add(ActivityLog(
                account_id=order.account_id, event_type=f"{kind}_sent",
                message=f"{action} по заказу #{order.fp_order_id}",
                external_event_id=str(order.id),
            ))
            await db.commit()

            if delivery and lot.auto_deactivate_on_empty and not self.dry_run:
                if await db.scalar(available_items(lot.id).limit(1)) is None:
                    await client.deactivate_lot(lot.fp_lot_id)
                    lot.is_active = False
                    await db.commit()
