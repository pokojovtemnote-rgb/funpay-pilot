"""Resolve buyer questions against this account's orders, without exposing stock contents."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.dates import shop_timezone
from app.core.config import get_settings
from app.core.models import ChatMessage, ChatThread, Lot, Order, StockItem, utcnow


class InvalidOrderChoice(Exception):
    """The requested order cannot be used for this conversation."""


def as_utc(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def normalized(value: str) -> str:
    return " ".join(value.casefold().replace("ё", "е").split())


_REFERENCE = re.compile(
    r"(?:[#№]\s*|/orders/)([a-z0-9][a-z0-9_-]{0,63})(?!\w)"
    r"|\b(?:заказ(?:а|у|ом|е)?|номер|order)\s*[:№#-]?\s*"
    r"(?=[a-z0-9_-]*\d)([a-z0-9][a-z0-9_-]{3,63})(?!\w)", re.I,
)
# Accept a bare number sent in response to a clarification. Avoid interpreting
# a product denomination or a word in the middle of a sentence as an order.
_BARE_NUMBER = re.compile(r"(?=[a-z0-9_-]*[a-z])(?=[a-z0-9_-]*\d)[a-z0-9][a-z0-9_-]{4,15}|\d{6,16}", re.I)
_REF_ONLY = re.compile(r"(?:(?:вот|это|мой|его|он|номер|заказ[ау]?|order|по)\s*)*[:.,!?\s-]*")
_GUIDE = re.compile(r"активир|активац|как (?:мне )?(?:использ|ввести|ввод|погаси|установ|запуст)"
                    r"|куда (?:ввод|встав|ввест|заход)|инструкци|redeem|how to (?:use|activate)")
_DELIVERY = re.compile(
    r"где .{0,30}(?:код|ключ|товар|заказ|покупк|ссылк)|не (?:приш|получ|вижу|наш[её]л)"
    r"|когда .{0,20}(?:будет|выда|пришл|отправ|прид|получ)|выдач|доставк|отправил"
    r"|как (?:мне )?(?:забрать|получить)|жду (?:товар|код|заказ|ключ)|сколько ждать"
    r"|ничего нет|пусто|нет (?:товара|кода|ключа)|(?:дайте|пришлите|скиньте|отправьте) .{0,15}(?:код|ключ)|where is|delivery"
)
_STATUS = re.compile(
    r"\bзаказ(?:а|у|ом|е|ы)?\b|статус|оплатил|заплатил|платеж|прошла оплата|оплата прошла"
    r"|купил|приобрел|списал|вы получили оплату|order status|already paid"
)
_CONFIRM = re.compile(r"как .{0,18}(?:подтверд|закрыть)|где .{0,12}подтверд|закрыл заказ")
_MISSING = re.compile(r"не (?:приш|получ|вижу|нашел)|ничего нет|пусто|нет (?:товара|кода|ключа)")
_CONDITIONS = re.compile(
    r"\b(?:регион\w*|стран[аеыу]|услови\w*|подходит|подойдет|совместим\w*|срок действия"
    r"|срок годности|платформ\w*|на сколько дней|ограничени\w*|регистрация|в наличии)\b"
)
_GENERIC = set("аккаунт аккаунта подписка подписку карта карты ключ товар код для дней месяц руб рублей "
               "подарочная пополнение выдача после оплаты купить заказ game gift card автоматическая".split())


def references(text: str) -> set[str]:
    value = normalized(text).strip(" .?!")
    if _BARE_NUMBER.fullmatch(value):
        return {value}
    return {(a or b).casefold() for a, b in _REFERENCE.findall(text)}


def redact_references(text: str) -> str:
    if _BARE_NUMBER.fullmatch(normalized(text).strip(" .?!")):
        return "[номер заказа]"
    return _REFERENCE.sub("[номер заказа]", text)


def intent_of(question: str) -> str:
    value = normalized(question)
    if _MISSING.search(value) or re.search(r"^где (?:мой )?(?:[#№]|[a-z]{3,}\b)|сколько (?:дней|часов|минут) ждать", value):
        return "delivery"
    if _CONDITIONS.search(value) or any(p.search(value) for p in _TOPICS.values()):
        return "question"
    if _GUIDE.search(value):
        return "instructions"
    if _CONFIRM.search(value):
        return "confirmation"
    if _DELIVERY.search(value):
        return "delivery"
    if _STATUS.search(value):
        return "status"
    if references(value) and len(_REFERENCE.sub("", value).strip(" .!?,:")) < 4:
        return "status"
    return "question"


@dataclass(frozen=True)
class OrderCard:
    id: int
    number: str
    title: str
    quantity: int
    status: str
    created_at: datetime
    checked_at: datetime | None
    delivery: str
    delivered_at: datetime | None
    lot_id: int | None
    instructions: str
    description: str
    fresh: bool

    def facts(self):
        # Exclude financials, credentials, buyer data and the seller's internal IDs.
        return dict(title=self.title, quantity=self.quantity, status=self.status,
                    delivery=self.delivery, fresh=self.fresh)

    def public(self):
        return {**self.facts(), "id": self.id, "number": self.number, "lot_id": self.lot_id,
                "created_at": self.created_at, "checked_at": self.checked_at,
                "delivered_at": self.delivered_at, "has_instructions": bool(self.instructions)}

    def revision(self):
        return hashlib.sha256(repr(self.signature()).encode()).hexdigest()[:20]

    def signature(self):
        # An identical status refresh changes checked_at, but does not invalidate a draft.
        return (self.id, self.number, self.status, self.delivery, self.delivered_at,
                self.fresh, self.quantity, self.title, self.lot_id, self.instructions, self.description)


@dataclass(frozen=True)
class OrderContext:
    orders: tuple[OrderCard, ...]
    selected: OrderCard | None
    reason: str
    intent: str
    missing: bool = False
    follow_up: str = ""

    def public(self):
        return dict(orders=[item.public() for item in self.orders],
                    selected_id=self.selected.id if self.selected else None,
                    reason=self.reason, intent=self.intent)

    def signature(self):
        return (self.reason, self.intent, self.missing, self.follow_up, self.selected.signature() if self.selected else None)


def _delivery(row) -> str:
    if row.is_sold:
        return "sent"
    if row.reserved:
        return "reserved"
    if row.status != "paid":
        return "none"
    if row.delivery_pending and row.auto_delivery_enabled and row.is_active:
        return "queued" if row.available else "empty"
    return "manual"


async def buyer_orders(db: AsyncSession, thread: ChatThread) -> tuple[OrderCard, ...]:
    """Prefer a stable FunPay ID. Legacy rows require an unambiguous exact username."""
    aid, name, buyer = thread.account_id, thread.buyer_username, thread.buyer_id
    if not name and not buyer:
        return ()
    by_name = None
    if name:
        other = await db.scalar(select(ChatThread.id).where(
            ChatThread.account_id == aid, ChatThread.id != thread.id,
            ChatThread.buyer_username == name, ChatThread.is_active.is_(True),
        ).limit(1))
        if other is None:
            by_name = Order.buyer_username == name
            if buyer:
                conflict = await db.scalar(select(Order.id).where(
                    Order.account_id == aid, by_name, Order.buyer_id != buyer
                ).limit(1))
                by_name = None if conflict else and_(by_name, Order.buyer_id.is_(None))
            else:
                ids = await db.scalars(select(Order.buyer_id).where(
                    Order.account_id == aid, by_name, Order.buyer_id.is_not(None)
                ).distinct().limit(2))
                if len(ids.all()) > 1:
                    return ()
    if buyer:
        owner = Order.buyer_id == buyer
        if by_name is not None:
            owner = or_(owner, by_name)
    elif by_name is not None:
        owner = by_name
    else:
        return ()
    spare = StockItem.__table__.alias("spare")
    available = select(spare.c.id).where(
        spare.c.lot_id == Lot.id, spare.c.order_id.is_(None), spare.c.is_sold.is_(False)
    ).exists()
    from sqlalchemy import func
    rows = await db.execute(
        select(Order.id, Order.fp_order_id, Order.title, Order.quantity, Order.status, Order.created_at,
               Order.checked_at, Order.delivery_pending, Lot.id.label("lot_id"), Lot.title.label("lot_title"),
               Lot.description, Lot.ai_instructions, Lot.auto_delivery_enabled, Lot.is_active,
               func.count(StockItem.id).label("reserved"),
               (func.count(StockItem.id).filter(StockItem.is_sold.is_(True)) == Order.quantity).label("is_sold"),
               func.max(StockItem.sold_at).label("sold_at"), available.label("available"))
        .select_from(Order)
        .outerjoin(Lot, and_(Lot.id == Order.lot_id, Lot.account_id == aid, or_(
            Order.lot_verified.is_(True),
            and_(Order.lot_verified.is_(None), Order.title == Lot.title),
        )))
        .outerjoin(StockItem, and_(StockItem.order_id == Order.id, StockItem.lot_id == Lot.id))
        .where(Order.account_id == aid, owner).group_by(Order.id)
        .order_by(Order.created_at.desc(), Order.id.desc())
    )
    settings = get_settings()
    interval = settings.analytics_sync_interval_sec or settings.default_check_interval_sec
    now = utcnow()
    threshold = now - timedelta(seconds=min(900, max(300, interval * 2)))
    return tuple(OrderCard(
        id=row.id, number=row.fp_order_id, title=row.title or row.lot_title or "Товар",
        status=row.status.lower(), quantity=row.quantity, created_at=as_utc(row.created_at),
        checked_at=as_utc(row.checked_at), delivered_at=as_utc(row.sold_at), delivery=_delivery(row),
        lot_id=row.lot_id, instructions=row.ai_instructions or "", description=row.description or "",
        fresh=bool(row.checked_at and threshold <= as_utc(row.checked_at) <= now),
    ) for row in rows)


def _tokens(text):
    text = re.sub(r"(?<=\d) (?=\d{3}\b)", "", normalized(text))
    return {t for t in re.findall(r"[a-zа-я0-9]+", text) if len(t) >= 2 and t not in _GENERIC}


def _product(orders, text):
    words = _tokens(text)
    variants = {w for w in words if w.isdigit() and len(w) >= 3}
    matches = []
    for order in orders:
        title = _tokens(order.title)
        overlap = words & title
        if any(len(w) >= 3 and not w.isdigit() for w in overlap):
            if variants and not variants.issubset(title):
                continue
            matches.append((len(overlap), order))
    if not matches:
        return []
    best = max(score for score, _ in matches)
    return [order for score, order in matches if score == best]


def resolve(orders, question, *, history=(), order_id=None, action="reply"):
    """Never look up a buyer-supplied number outside this conversation."""
    intent = intent_of(question) if action == "reply" else action
    value = normalized(question).strip(" .?!")
    missing = bool(_MISSING.search(value))
    follow_up = ""

    def result(order, reason):
        return OrderContext(orders, order, reason, intent, missing, follow_up)

    indexed = {order.number.casefold(): order for order in orders}
    chosen = next((order for order in orders if order.id == order_id), None)
    if order_id is not None and not chosen:
        raise InvalidOrderChoice
    refs = references(question)
    if value in indexed:
        refs = {value}
    if refs:
        if len(refs) > 1:
            return result(None, "ambiguous")
        exact = indexed.get(next(iter(refs)))
        if not exact:
            return result(None, "unknown")
        if chosen and chosen.id != exact.id:
            raise InvalidOrderChoice
        if action == "reply" and (value in indexed or _REF_ONLY.fullmatch(_REFERENCE.sub("", value))):
            # A common exchange is «Как активировать?» → «Номер заказа?» → «#…».
            # Keep the purpose of that question, but never switch a named order.
            intent = "status"
            for previous in history[:2]:
                if references(previous):
                    break
                prior_intent = intent_of(previous)
                if _CONDITIONS.search(normalized(previous)) or any(
                        p.search(normalized(previous)) for p in _TOPICS.values()):
                    follow_up, intent = previous, "question"
                    break
                if prior_intent != "question":
                    intent = prior_intent
                    missing = bool(_MISSING.search(normalized(previous)))
                    break
        return result(exact, "number")
    if chosen:
        return result(chosen, "seller")
    if not orders:
        return result(None, "none")
    if re.search(r"\b(?:друг(?:ой|ому|ого)|оба|все|второй|первый) заказ", value):
        return result(None, "ambiguous")

    matches = _product(orders, question)
    if len(matches) == 1:
        return result(matches[0], "product")
    if len(matches) > 1:
        return result(None, "ambiguous")
    # If the buyer names a different product or denomination, don't assume that
    # their most recent purchase is what they mean.
    if intent != "question" and (re.search(r"\b\d{3,}\b", value)
            or re.search(r"\b(?!(?:where|the|order|status|delivery|how|activate|redeem|use|already|paid|code|key|this|my)\b)[a-z]{3,}\b", value)):
        return result(None, "unknown")
    for previous in history:
        prior = references(previous)
        bare = normalized(previous).strip(" .!?")
        if bare in indexed:
            prior = {bare}
        if prior:
            if len(prior) != 1 or not prior.issubset(indexed):
                return result(None, "unknown")
            return result(indexed[next(iter(prior))], "history")
        products = _product(orders, previous)
        if len(products) == 1 and intent != "question":
            return result(products[0], "history")
        if products:
            break
    if len(orders) == 1:
        return result(orders[0], "only")
    active = [o for o in orders if o.status in {"paid", "pending", "created", "dispute"}]
    if len(active) == 1 and intent in {"status", "delivery"}:
        return result(active[0], "active")
    return result(None, "ambiguous")


async def context_for(db, thread, question=None, *, order_id=None, action="reply", message_id=None):
    recent = list((await db.execute(select(ChatMessage.id, ChatMessage.text, ChatMessage.created_at).where(
        ChatMessage.thread_id == thread.id, ChatMessage.account_id == thread.account_id,
        ChatMessage.direction == "incoming", ChatMessage.is_system.is_(False),
    ).order_by(ChatMessage.id.desc()).limit(6))).all())
    if question is None and recent:
        message_id, question = recent[0].id, recent[0].text
    cutoff = utcnow() - timedelta(hours=2)
    history = [row.text for row in recent if row.id != message_id and as_utc(row.created_at) >= cutoff]
    return resolve(await buyer_orders(db, thread), question or "", history=history,
                   order_id=order_id, action=action)


def _time_label(value: datetime) -> str:
    local = value.astimezone(shop_timezone())
    offset = local.strftime("%z")
    return f"{local:%d.%m в %H:%M} (UTC{offset[:3]}:{offset[3:]})"


_TOPICS = {
    "Регион": re.compile(r"\b(?:регион\w*|стран[аеыу]|географи\w*|region)\b"),
    "Платформа": re.compile(r"\b(?:платформ\w*|устройств\w*|консол\w*|platform)\b"),
    "Срок действия": re.compile(r"\b(?:срок\w*|на сколько|сколько (?:дней|месяцев)|до какого|действует|длительность)\b"),
    "Требования": re.compile(r"\b(?:требовани\w*|что (?:нужно|требуется) для|минимальн\w* услови\w*)\b"),
}
_LABEL = re.compile(r"^\s*(регион|платформа|срок действия|требования)\s*[:—–-]\s*(.+)$", re.I)


def _terms(order: OrderCard, question: str) -> str | None:
    """Quote only explicit seller facts for the requested topic, never infer compatibility."""
    requested = [label for label, pattern in _TOPICS.items() if pattern.search(normalized(question))]
    if not requested:
        return None
    facts = {}
    for line in order.instructions.splitlines():
        if match := _LABEL.fullmatch(line):
            key, value = match.groups()
            label = key.capitalize()
            if label in facts or len(value) > 250:
                return None
            facts[label] = value.strip()
    if not all(key in facts for key in requested):
        return None
    return "\n".join(f"{key} — {facts[key]}" for key in requested)


def factual_answer(context: OrderContext, question: str) -> tuple[str, str] | None:
    """Critical facts and clarifications don't need a cloud model or an invented ETA."""
    order, intent = context.selected, context.intent
    if not order:
        if context.reason == "unknown":
            return "Не нашёл этот заказ в нашей переписке. Проверьте номер в разделе «Покупки» и пришлите его с #.", "clarify"
        if intent != "question" or references(question):
            return "Подскажите номер заказа из раздела «Покупки» на FunPay, чтобы я проверил именно его. Нужен только номер с #.", "clarify"
        return None

    if order.status == "dispute":
        return "Диалог передан продавцу.", "human"
    prefix = f"По заказу #{order.number}"
    if intent == "question":
        if order.status in {"paid", "closed", "completed"} and (terms := _terms(order, question)):
            return f"{prefix}\n{terms}", "guide"
        return None
    if order.status in {"cancelled", "canceled", "refunded"}:
        status = "отмечен возврат" if order.status == "refunded" else "заказ отменён"
        return f"{prefix} в FunPay {status}. Если статус у вас другой, напишите об этом здесь.", "facts"
    if order.status in {"created", "pending", "unknown"}:
        return f"{prefix} пока нет подтверждения оплаты. Проверьте статус в «Покупках». Повторно платить не нужно.", "facts"
    if order.status not in {"paid", "closed", "completed"}:
        return f"{prefix} нужно сверить статус с продавцом.", "review"
    if order.delivery == "reserved":
        return f"{prefix} отправку пока не удалось подтвердить. Передал заказ продавцу для проверки.", "review"
    if intent == "instructions":
        if order.instructions:
            return f"Как использовать «{order.title[:140]}» по заказу #{order.number}\n\n{order.instructions}", "guide"
        return (f"Уточню у продавца, как активировать товар по заказу #{order.number}. "
                "Напишите, на каком шаге возник вопрос.", "review")
    if order.status in {"closed", "completed"}:
        message = f"Заказ #{order.number} уже закрыт на FunPay."
    elif not order.fresh:
        message = f"{prefix} при последней проверке была отмечена оплата."
    else:
        message = f"Оплата заказа #{order.number} подтверждена."
    if intent == "confirmation":
        if order.status == "paid":
            message += " После получения и проверки товара откройте «Покупки» на FunPay, выберите этот заказ и подтвердите выполнение."
        return message, "facts"
    if order.delivery == "sent":
        when = " " + _time_label(order.delivered_at) if order.delivered_at else ""
        if intent == "delivery":
            message = f"Товар по заказу #{order.number} отправлен в этот чат{when}."
        else:
            message += f" Товар отправлен в этот чат{when}."
        if context.missing or _MISSING.search(normalized(question)):
            return message + " Передал продавцу просьбу проверить доставку.", "review"
        if intent == "delivery":
            message += " Проверьте переписку выше."
    elif order.status in {"closed", "completed"} and context.missing:
        return message + " Подтверждения выдачи в чате нет. Передал заказ продавцу для проверки.", "review"
    elif order.status == "paid":
        if order.delivery == "empty":
            return message + " Автовыдача задерживается. Передал продавцу просьбу проверить заказ.", "review"
        if order.delivery == "queued" and order.fresh:
            message += " Товар в очереди на выдачу. Следите за сообщениями в этом чате."
        elif intent == "delivery":
            return message + " Подтверждения отправки пока нет. Передал заказ продавцу для проверки.", "review"
    return message, "facts"
