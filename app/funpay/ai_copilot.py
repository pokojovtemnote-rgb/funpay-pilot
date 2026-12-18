"""Owner-only intent router. Untrusted model output never enters the action dispatcher."""
import re
from contextlib import aclosing
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import func, select, update

from app.analytics.service import REVENUE_STATUSES
from app.core.database import get_session_factory
from app.core.models import ActivityLog, BlockedBuyer, ChatThread, Lot, Order, PriceRule, StockItem
from app.funpay.ai_responder import AiResponder, AiUnavailable
from app.funpay.bumper import radar
from app.funpay.client_factory import build_client_for_account
from app.funpay.delivery import available_items
from app.funpay.knowledge import blocked, unsafe


async def attention(db, aid):
    result = []
    for t in await db.scalars(select(ChatThread).where(
            ChatThread.account_id == aid, ChatThread.needs_human.is_(True))):
        result.append(dict(kind="buyer", id=t.id, label=f"Диалог · {t.buyer_username}"))
    counts = await db.execute(select(Lot, func.count(StockItem.id).filter(StockItem.order_id.is_(None)),
        func.count(StockItem.order_id)).outerjoin(StockItem, (StockItem.lot_id == Lot.id)
        & StockItem.is_sold.is_(False)).where(Lot.account_id == aid).group_by(Lot.id))
    for lot, count, reserved in counts:
        if reserved:
            result.append(dict(kind="reserve", id=lot.id, label=f"Резерв · {lot.title} × {reserved}"))
        if lot.is_active and count < 3:
            result.append(dict(kind="low", id=lot.id, count=count, label=f"Остаток · {lot.title} × {count}"))
    for o in await db.scalars(select(Order).where(Order.account_id == aid, (
            (Order.cost_snapshot.is_(None) & Order.status.in_(REVENUE_STATUSES)) | (Order.review_rating <= 3)))):
        if o.review_rating and o.review_rating <= 3:
            result.append(dict(kind="review", id=o.id, label=f"#{o.fp_order_id} · {o.review_rating}★",
                               draft=o.review_draft))
        if o.cost_snapshot is None and o.status in REVENUE_STATUSES:
            result.append(dict(kind="cost", id=o.lot_id, label=f"Без затрат · #{o.fp_order_id} · {o.title}"))
    return result


async def ask(db, account, scheduler, config, question):
    aid = account.id
    q = question.casefold()
    match = re.search(r"(?:#|лот\w*\s+)(\d+)", q)
    lot = await db.get(Lot, int(match[1])) if match else None
    if lot and lot.account_id != aid:
        lot = None
    if "миним" in q and lot and re.search("подним|повысь|увелич|сниз|уменьш|опуст", q):
        amount = re.search(r"на\s+(\d{1,8}(?:[.,]\d{1,2})?)", q)
        rule = await db.scalar(select(PriceRule).where(PriceRule.lot_id == lot.id))
        if not (rule and amount and rule.min_price):
            return "Укажите лот с заданным минимумом и сумму изменения в рублях.", None
        delta = int(Decimal(amount[1].replace(",", ".")) * 100)
        new = rule.min_price + (-delta if re.search("сниз|уменьш|опуст", q) else delta)
        if new < max(1, lot.cost_price or 0) or (rule.max_price and new > rule.max_price):
            return "Значение за пределами допустимого диапазона.", None
        return (f"Минимум #{lot.id} · {lot.title} · {rule.min_price/100:.2f} → {new/100:.2f} ₽",
                dict(kind="minimum", lot=lot.id, old=rule.min_price, new=new))
    block = re.fullmatch(r"добавь\s+([\w.-]+)\s+в\s+чс", q)
    if block and not await blocked(db, aid, block[1]):
        return f"{block[1]} · разрешён → ЧС", dict(kind="block", buyer=block[1])
    reply = re.fullmatch(r"ответь\s+(?:покупателю\s+)?([\w.-]+)(?:\s*:\s*(.+))?", question, re.I | re.S)
    if reply:
        threads = [t for t in await db.scalars(select(ChatThread).where(
            ChatThread.account_id == aid, ChatThread.is_active.is_(True)))
            if (t.buyer_username or "").casefold() == reply[1].casefold()]
        if len(threads) == 1:
            t = threads[0]
            text = reply[2] or t.ai_draft
            if text and not unsafe(text):
                return f"{t.buyer_username} · не отправлено → {text}", dict(
                    kind="reply", thread=t.id, buyer=t.buyer_username, text=text, last=str(t.last_message_at))
        return "Нужен один активный диалог и безопасный текст после двоеточия.", None
    if lot and re.search("описан|заголов", q):
        if config.enabled:
            try:
                copy = await AiResponder(get_session_factory()).improve(config, lot, await radar(account, lot))
                return "\n".join(copy["titles"] + [copy["description"]]), None
            except AiUnavailable:
                pass
        return "Для анализа конкурентов подключите модель.", None
    if lot and re.search("цен|репрайс", q):
        logs = await db.scalars(select(ActivityLog).where(ActivityLog.account_id == aid,
            ActivityLog.event_type.like("repricer%")).order_by(ActivityLog.id.desc()))
        records = [f"{x.message} · {x.details.get('reason', '')}" for x in logs
                   if (x.details or {}).get("lot_id") == lot.id][:5]
        return "\n".join(records) or "Пока нет решений по этому лоту.", None
    if re.search("диалог|чат|проблем", q):
        lines = [f"{t.buyer_username} · {(t.ai_draft_meta or {}).get('summary_for_seller') or t.last_message_text}"
                 for t in await db.scalars(select(ChatThread).where(
                     ChatThread.account_id == aid, ChatThread.needs_human.is_(True)))]
        return "\n".join(lines) or "Нет открытых обращений.", None
    if re.search("остат|склад|резерв|себестоим|пуст|затрат|отзыв", q):
        rows = await attention(db, aid)
        if "скрой" in q and "пуст" in q:
            ids = [x["id"] for x in rows if x.get("count") == 0]
            if ids:
                return f"Лоты {ids} · активны → скрыты на FunPay", dict(kind="hide", ids=ids)
        kinds = ({"cost"} if re.search("себестоим|затрат", q) else
                 {"review"} if "отзыв" in q else {"low", "reserve"})
        return "\n".join(x["label"] for x in rows if x["kind"] in kinds) or "Всё в порядке.", None
    lines = []
    for period in ("today", "7d", "30d"):
        s = await scheduler.analytics.get_summary(aid, period)
        lines.append(f"{period} · прибыль {s.net_profit/100:.2f} ₽ · маржа {s.average_margin_percent:.1f}%"
                     f" · без себестоимости {s.orders_missing_cost}")
    return "\n".join(lines), None


async def execute(db, account, scheduler, action):
    aid = account.id
    kind = action["kind"]
    stale = HTTPException(409, "Данные изменились, запросите новый предпросмотр")
    if kind == "minimum":
        lot = await db.get(Lot, action["lot"])
        if not lot or lot.account_id != aid or action["new"] < (lot.cost_price or 0):
            raise stale
        changed = await db.execute(update(PriceRule).where(
            PriceRule.lot_id == lot.id, PriceRule.min_price == action["old"],
            PriceRule.max_price.is_(None) | (PriceRule.max_price >= action["new"])
        ).values(min_price=action["new"]))
        if not changed.rowcount:
            raise stale
    elif kind == "block":
        if await blocked(db, aid, action["buyer"]):
            raise stale
        db.add(BlockedBuyer(account_id=aid, buyer_username=action["buyer"]))
    elif kind == "reply":
        thread = await db.get(ChatThread, action["thread"])
        if (not thread or thread.account_id != aid or thread.buyer_username != action["buyer"]
                or str(thread.last_message_at) != action["last"] or not thread.is_active):
            raise stale
        await db.commit()
        await scheduler.chat_service.send_reply(thread.id, action["text"], account_id=aid)
    elif kind == "hide":
        if scheduler.dry_run:
            raise HTTPException(409, "Включён Dry Run")
        await db.commit()
        async with aclosing(build_client_for_account(account)) as client:
            for key in action["ids"]:
                lot = await db.get(Lot, key)
                if (not lot or lot.account_id != aid or not lot.is_active
                        or await db.scalar(available_items(key).limit(1))):
                    raise stale
                await client.deactivate_lot(lot.fp_lot_id)
                lot.is_active = False
                await db.commit()
    else:
        raise stale
