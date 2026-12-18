"""Остатки без раскрытия содержимого, пополнение и бухгалтерская выгрузка."""

import csv
from decimal import Decimal
from io import StringIO

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import Field
from sqlalchemy import delete, select

from app.analytics.service import REVENUE_STATUSES, order_profit
from app.core.models import Lot, Order, StockItem
from app.funpay.delivery import check_stock, stock_bulk
from app.web.api import Account, DB, Payload, Scheduler, fields, owned

router = APIRouter(prefix="/api")


class Bulk(Payload):
    items: list[str] | str = Field(repr=False, exclude=True)


@router.get("/lots/{lot_id}/stock")
async def inventory(lot_id: int, account: Account, db: DB):
    await owned(db, Lot, lot_id, account)
    rows = await db.execute(
        select(StockItem.id, StockItem.order_id, StockItem.is_sold,
               StockItem.sold_at, StockItem.created_at, Order.fp_order_id)
        .outerjoin(Order, (Order.id == StockItem.order_id) & (Order.account_id == account.id))
        .where(StockItem.lot_id == lot_id)
        .order_by(StockItem.id.desc())
    )
    counts = {"available": 0, "reserved": 0, "sold": 0}
    items = []
    for row in rows:
        state = "sold" if row.is_sold else "reserved" if row.order_id is not None else "available"
        counts[state] += 1
        items.append({
            **fields(row, "id order_id fp_order_id is_sold sold_at created_at"),
            "status": state, "masked": "****",
        })
    return {**counts, "items": items}


@router.post("/lots/{lot_id}/stock/bulk")
async def import_stock(lot_id: int, body: Bulk, account: Account, db: DB):
    lot = await owned(db, Lot, lot_id, account)
    data = body.items if isinstance(body.items, list) else body.items.splitlines()
    lines = [s.strip() for s in data if s.strip()]
    if not 1 <= len(lines) <= 1000 or any(
        len(s) > 2000 or "\n" in s or "\r" in s for s in lines
    ):
        raise HTTPException(422, "Загрузите от 1 до 1000 строк, до 2000 символов в каждой")
    return await stock_bulk(db, lot, lines)


@router.delete("/stock/{item_id}", status_code=204)
async def discard(item_id: int, account: Account, db: DB):
    result = await db.execute(
        delete(StockItem).where(
            StockItem.id == item_id, StockItem.order_id.is_(None), StockItem.is_sold.is_(False),
            StockItem.lot_id.in_(select(Lot.id).where(Lot.account_id == account.id)),
        ).returning(StockItem.lot_id)
    )
    lot_id = result.scalar_one_or_none()
    if lot_id is None:
        raise HTTPException(404, "Свободный товар не найден")
    await check_stock(db, await db.get(Lot, lot_id))
    await db.commit()


def csv_text(value: str | None) -> str:
    """Не позволяем пользовательским строкам стать формулами при открытии CSV."""
    text = (value or "").strip()
    return "'" + text if text.startswith(("=", "+", "-", "@")) else text


def amount(value: int | None) -> str:
    return "" if value is None else format(Decimal(value).scaleb(-2), ".2f").replace(".", ",")


@router.get("/orders/export.csv")
async def export_orders(account: Account, db: DB):
    statement = (
        select(Order, Lot.title)
        .outerjoin(Lot, (Lot.id == Order.lot_id) & (Lot.account_id == account.id))
        .where(Order.account_id == account.id)
        .order_by(Order.created_at, Order.id)
        .execution_options(yield_per=250)
    )

    async def generate():
        stream = StringIO(newline="")
        writer = csv.writer(stream, delimiter=";")
        stream.write("\ufeff")
        writer.writerow(["Дата (UTC)", "Заказ", "Лот", "Выручка", "Себестоимость",
                         "Комиссия площадки", "Чистая прибыль", "Статус", "Валюта"])
        async for order, title in await db.stream(statement):
            payout = order.seller_payout
            fee = (order.buyer_paid - payout
                   if order.buyer_paid is not None and payout is not None else None)
            realized = order.status.lower() in REVENUE_STATUSES
            profit = order_profit(order) if realized and payout is not None else None
            writer.writerow([
                order.created_at.strftime("%Y-%m-%d %H:%M:%S"), csv_text(order.fp_order_id),
                csv_text(order.title or title), amount(payout if realized else None),
                amount(order.cost_snapshot if realized else None), amount(fee if realized else None),
                amount(profit), csv_text(order.status), csv_text(order.currency),
            ])
            if stream.tell() >= 32768:
                yield stream.getvalue()
                stream.seek(0)
                stream.truncate()
        yield stream.getvalue()

    return StreamingResponse(generate(), media_type="text/csv", headers={
        "Content-Disposition": 'attachment; filename="funpay-orders.csv"',
    })


async def resolve_reserve(db, account, item_id, sold):
    from sqlalchemy import update
    from app.core.models import utcnow

    result = await db.execute(update(StockItem).where(
        StockItem.id == item_id, StockItem.order_id.is_not(None), StockItem.is_sold.is_(False),
        StockItem.lot_id.in_(select(Lot.id).where(Lot.account_id == account.id))
    ).values(**({"is_sold": True, "sold_at": utcnow()} if sold else {"order_id": None})))
    if not result.rowcount:
        raise HTTPException(409, "Резерв не найден")
    await db.commit()
    return {"status": "sold" if sold else "available"}


@router.post("/stock/{item_id}/release")
async def release(item_id: int, account: Account, db: DB, scheduler: Scheduler):
    async with scheduler.sync_lock:
        return await resolve_reserve(db, account, item_id, False)


@router.post("/stock/{item_id}/confirm-sold")
async def confirm_sold(item_id: int, account: Account, db: DB, scheduler: Scheduler):
    async with scheduler.sync_lock:
        return await resolve_reserve(db, account, item_id, True)
