import asyncio
import re
from contextlib import aclosing, asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.analytics.service import REVENUE_STATUSES, order_profit
from app.core.database import get_session, get_session_factory
from app.core.models import (
    ActivityLog, AutoReplyCooldown, AutoReplyRule, ChatMessage, ChatThread,
    FpAccount, Lot, Order, PriceRule, StockItem, User, utcnow,
)
from app.core.scheduler import SchedulerService
from app.core.security import decrypt_golden_key, encrypt_golden_key, encrypt_proxy
from app.funpay.ai_responder import validate_knowledge
from app.funpay.bumper import radar
from app.funpay.client import FunPayClient
from app.funpay.delivery import check_stock, validate_template
from app.funpay.exceptions import FunPayAuthError, FunPayRateLimitError
from app.funpay.client_factory import build_client_for_account
from app.funpay.repricer import _to_minor

router = APIRouter(prefix="/api")
DB = Annotated[AsyncSession, Depends(get_session)]
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36")
connect_lock = asyncio.Lock()


def get_scheduler_service(request: Request) -> SchedulerService:
    if getattr(request.app.state, "scheduler", None) is None:
        request.app.state.scheduler = SchedulerService()
    return request.app.state.scheduler


Scheduler = Annotated[SchedulerService, Depends(get_scheduler_service)]


def fields(row, names):
    result = {}
    for name in names.split():
        value = getattr(row, name)
        if isinstance(value, datetime) and value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        result[name] = value
    return result


async def current_account():
    async with get_session_factory()() as db:
        accounts = (await db.scalars(
            select(FpAccount).join(User).where(User.status == "active")
            .order_by(FpAccount.is_active.desc(), FpAccount.id).limit(2)
        )).all()
        if len(accounts) > 1:
            raise HTTPException(409, "Для этой панели нужен один аккаунт")
        return accounts[0] if accounts else None


@asynccontextmanager
async def web_session(account: FpAccount, scheduler: SchedulerService):
    try:
        yield
    except (FunPayAuthError, FunPayRateLimitError) as exc:
        await scheduler.record_account_error("панель", account, exc)
        raise


async def active_account(scheduler: Scheduler):
    account = await current_account()
    if not account or not account.is_active:
        raise HTTPException(409, "Подключите аккаунт FunPay")
    async with web_session(account, scheduler):
        yield account


Account = Annotated[FpAccount, Depends(active_account)]


async def owned(db, model, key, account):
    row = await db.scalar(select(model).where(model.id == key, model.account_id == account.id))
    if row is None:
        raise HTTPException(404, "Запись не найдена")
    return row


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False, hide_input_in_errors=True)


class Connection(Payload):
    golden_key: str = Field(repr=False, exclude=True, min_length=5, max_length=2048, pattern=r"^[a-zA-Z0-9._~+/=%-]+$")
    user_agent: str | None = Field(None, max_length=1024, pattern=r"^[ -~]*$")
    proxy_url: str | None = Field(None, repr=False, exclude=True, max_length=2048)

    @field_validator("golden_key", mode="before")
    @classmethod
    def clean_key(cls, value):
        if not isinstance(value, str) or len(value) > 32768:
            raise ValueError("Invalid cookie")
        raw = value.strip().strip("\"'").strip()
        raw, header = re.subn(r"^cookie\s*:\s*", "", raw, flags=re.I)
        matches = re.findall(r"(?:^|;)\s*golden_key\s*=\s*([^;]*)", raw)
        if len(matches) > 1 or (not matches and (header or ";" in raw or "=" in raw.rstrip("="))):
            raise ValueError("Expected one golden_key")
        return (matches[0] if matches else raw).strip().strip("\"'").strip()


def public_profile(account):
    if not account:
        return {"is_active": False, "has_proxy": False, "golden_key": None,
                "fp_username": None, "fp_user_id": None, "last_checked_at": None}
    key = decrypt_golden_key(account.golden_key_enc)
    return {**fields(account, "fp_username fp_user_id is_active last_checked_at last_sync_at always_online_enabled review_guard nudge_hours"),
            "golden_key": "****" + (key[-4:] if len(key) > 4 else ""),
            "has_proxy": bool(account.proxy_url)}


@router.get("/account")
async def account_status():
    return public_profile(await current_account())


@router.post("/account/connect")
async def connect(body: Connection, db: DB, scheduler: Scheduler):
    proxy = body.proxy_url or None
    ua = body.user_agent or UA
    if body.golden_key in ua or (proxy and proxy in ua):
        raise HTTPException(422, "Проверьте User-Agent")
    encrypted = encrypt_golden_key(body.golden_key)
    async with connect_lock, scheduler.price_lock:
        account = await current_account()
        try:
            if proxy:
                url = httpx.URL(proxy)
                if not url.host or url.scheme not in {"http", "https", "socks5", "socks5h"}:
                    raise ValueError()
            client = FunPayClient(body.golden_key, ua, proxy_url=proxy,
                                  account_key=f"account-{account.id}" if account else "connect")
        except (ValueError, httpx.InvalidURL):
            raise HTTPException(422, "Проверьте адрес прокси") from None
        async with aclosing(client):
            profile = await client.verify_and_get_profile()
        if account and account.fp_user_id != str(profile.user_id):
            raise HTTPException(409, "Нельзя заменить продавца с сохранением чужих данных")
        if not account:
            owner = await db.scalar(select(User).where(User.username == "local"))
            if not owner:
                owner = User(username="local", password_hash="!")
                db.add(owner)
                await db.flush()
            account = FpAccount(user_id=owner.id, fp_user_id=str(profile.user_id))
        account.fp_username = profile.username
        account.golden_key_enc = encrypted
        account.user_agent = ua
        account.proxy_url = encrypt_proxy(proxy) if proxy else None
        account.last_checked_at = utcnow()
        account.is_active = True
        db.add(account)
        await db.commit()
        profile_data = public_profile(account)
    # Only failures of the newly verified session may invalidate it. An
    # unsuccessful attempt to replace credentials leaves existing access intact.
    async with web_session(account, scheduler):
        profile_data["sync"] = await synchronize(account, scheduler, initial=True)
    return profile_data


async def store_lots(account_id, remote):
    async with get_session_factory()() as db:
        existing = {row.fp_lot_id: row for row in await db.scalars(
            select(Lot).where(Lot.account_id == account_id)
        )}
        now = utcnow()
        # The seller parser rejects incomplete pages. Keep historical rows and
        # stock, but exclude withdrawn offers from all live automation.
        visible = {str(item.lot_id) for item in remote}
        for key in existing.keys() - visible:
            existing[key].is_active = False
        created = 0
        for item in remote:
            lot = existing.get(str(item.lot_id))
            if lot is None:
                lot = Lot(account_id=account_id, fp_lot_id=str(item.lot_id))
                db.add(lot)
                created += 1
            lot.title = item.title
            if lot.subcategory_id and lot.subcategory_id != str(item.subcategory_id):
                lot.category_id = None
                lot.next_bump_at = None
            lot.subcategory_id = str(item.subcategory_id)
            if getattr(item, "game_id", None):
                lot.category_id = str(item.game_id)
            if getattr(item, "description", None):
                lot.description = item.description
            lot.current_price = _to_minor(item.price)
            lot.observed_at = now
            lot.is_active = True
        await db.execute(update(FpAccount).where(FpAccount.id == account_id)
                         .values(last_checked_at=now, last_sync_at=now))
        db.add(ActivityLog(account_id=account_id, event_type="lots_sync",
                           message=f"Синхронизировано лотов — {len(remote)}"))
        await db.commit()
        return {"synced": len(remote), "created": created, "updated": len(remote) - created}


async def synchronize(account, scheduler, *, initial=False):
    """Import independently so a broken chat page does not roll back a verified profile."""
    result = dict(synced=0, orders=0, chats=0, errors=[])
    async with scheduler.sync_lock, aclosing(build_client_for_account(account)) as client:
        for part in ("lots", "orders", "chats"):
            try:
                if part == "lots":
                    async with scheduler.price_lock:
                        remote = await client.get_seller_lots()
                        if str(client.user_id) != account.fp_user_id:
                            raise FunPayAuthError("Unexpected account")
                        result.update(await store_lots(account.id, remote))
                elif part == "orders":
                    orders = await scheduler.analytics.sync_orders(account.id, client=client)
                    result["orders"] = len(orders)
                else:
                    chats = await scheduler.chat_service.sync_account(account.id, client=client)
                    result["chats"] = chats.threads_count
            except (FunPayAuthError, FunPayRateLimitError):
                # Stop the chain immediately. Never retry a blocked session.
                raise
            except Exception:
                if not initial and part == "lots":
                    raise
                result["errors"].append(part)
    return result


@router.post("/account/sync-lots")
async def sync_lots(account: Account, scheduler: Scheduler):
    return await synchronize(account, scheduler)


class Preferences(Payload):
    always_online_enabled: bool = False
    review_guard: bool = False
    nudge_hours: int | None = Field(None, ge=1, le=720)


@router.patch("/account/preferences")
async def preferences(body: Preferences, account: Account, db: DB):
    await db.execute(update(FpAccount).where(FpAccount.id == account.id)
                     .values(**body.model_dump(exclude_unset=True)))
    await db.commit()
    return body.model_dump(exclude_unset=True)


class Bump(Payload):
    lot_id: int | None = None


@router.post("/lots/bump-now")
async def bump_now(account: Account, scheduler: Scheduler, db: DB, body: Bump | None = None):
    lot_id = body.lot_id if body else None
    if lot_id is not None:
        await owned(db, Lot, lot_id, account)
        await db.commit()
    async with aclosing(build_client_for_account(account)) as client:
        return await scheduler.bumper.run(account.id, client, lot_id=lot_id)


@router.get("/lots/{lot_id}/radar")
async def lot_radar(lot_id: int, account: Account, db: DB):
    lot = await owned(db, Lot, lot_id, account)
    await db.commit()
    return await radar(account, lot)


@router.get("/search")
async def search(account: Account, db: DB, q: str = Query(min_length=1, max_length=120)):
    # Python casefold also handles Cyrillic on a default SQLite installation.
    query = q.strip().lstrip("#").casefold()
    result = {}
    for model, key, columns in (
        (Lot, "lots", "id title fp_lot_id"),
        (Order, "orders", "id fp_order_id title buyer_username net_profit status lot_id"),
        (ChatThread, "chats", "id buyer_username"),
    ):
        result[key] = []
        statement = (select(*(getattr(model, c) for c in columns.split()))
                     .where(model.account_id == account.id).order_by(model.id.desc()))
        stream = await db.stream(statement.execution_options(yield_per=100))
        try:
            async for row in stream:
                if any(query in str(value).casefold() for value in row if value is not None):
                    result[key].append(dict(row._mapping))
                    if len(result[key]) == 20:
                        break
        finally:
            await stream.close()
    return result


Money = Annotated[int, Field(ge=0, le=10**12)]
Words = Annotated[list[Annotated[str, Field(min_length=1, max_length=150)]], Field(max_length=80)]


class Rule(Payload):
    only_online: bool = True
    marketplace_fee_percent: float | None = Field(None, ge=0, le=500)
    withdrawal_fee_percent: float = Field(0, ge=0, lt=100)
    min_profit_rub: float = Field(0, ge=0, le=100000000)
    target_position: int = Field(1, ge=1, le=3)
    ignore_dumpers_percent: float = Field(30, ge=0, le=100)
    enabled: bool = False
    min_price: Money | None = None
    max_price: Money | None = None
    step_rub: Money | None = None
    step_percent: Decimal | None = Field(None, gt=0, lt=100, decimal_places=3)
    include_keywords: Words = []
    exclude_keywords: Words = []
    floor_strategy: Literal["hold_min", "reset_max"] = "hold_min"
    dry_run: bool = True


class LotPatch(Rule):
    cost_price: Money | None = None
    description: str = Field("", max_length=8000)
    ai_instructions: str = Field("", max_length=2500)
    category_id: str | None = Field(None, pattern=r"^[1-9][0-9]{0,15}$")
    auto_deactivate_on_empty: bool = False
    auto_delivery_enabled: bool = False
    delivery_template: str = Field("{item}", min_length=1, max_length=1500)
    auto_bump_enabled: bool = False

    _guide = field_validator("ai_instructions")(validate_knowledge)
    _template = field_validator("delivery_template")(validate_template)


def lot_data(lot, stock_count=0):
    rule = Rule.model_validate(lot.price_rule, from_attributes=True) if lot.price_rule else Rule()
    return {**fields(lot, "id fp_lot_id title currency current_price cost_price is_active subcategory_id category_id "
                   "description ai_instructions auto_deactivate_on_empty auto_delivery_enabled delivery_template auto_bump_enabled next_bump_at"),
            "stock_count": stock_count,
            "price_rule": rule.model_dump()}


def lot_query(account):
    return select(Lot).options(selectinload(Lot.price_rule)).where(Lot.account_id == account.id)


@router.get("/lots")
async def lots(account: Account, db: DB):
    counts = dict((await db.execute(
        select(StockItem.lot_id, func.count()).join(Lot, StockItem.lot_id == Lot.id)
        .where(Lot.account_id == account.id, StockItem.is_sold.is_(False),
               StockItem.order_id.is_(None)).group_by(StockItem.lot_id)
    )).all())
    return [lot_data(row, counts.get(row.id, 0))
            for row in await db.scalars(lot_query(account).order_by(Lot.id))]


@router.patch("/lots/{lot_id}")
async def patch_lot(lot_id: int, body: LotPatch, account: Account, db: DB, scheduler: Scheduler):
    async with scheduler.price_lock:
        lot = await db.scalar(lot_query(account).where(Lot.id == lot_id))
        if not lot:
            raise HTTPException(404, "Лот не найден")
        changes = body.model_dump(exclude_unset=True)
        if changes.get("auto_delivery_enabled") and not lot.auto_delivery_enabled:
            await check_stock(db, lot)
        for name in LotPatch.model_fields.keys() - Rule.model_fields.keys():
            if name in changes:
                setattr(lot, name, changes.pop(name))
        if changes or lot.price_rule:
            data = lot_data(lot)["price_rule"] | changes
            lo, hi = data["min_price"], data["max_price"]
            if hi is not None and max(lo or 0, lot.cost_price or 0) > hi:
                raise HTTPException(422, "Максимум ниже минимума или себестоимости")
            if data["step_rub"] and data["step_percent"]:
                raise HTTPException(422, "Выберите один вид шага")
            if data["enabled"] and (not lo or not hi or not data["include_keywords"]
                                    or not (data["step_rub"] or data["step_percent"])):
                raise HTTPException(422, "Для включения задайте границы, шаг и ключевые слова")
            if not lot.price_rule:
                lot.price_rule = PriceRule()
            for name, value in data.items():
                setattr(lot.price_rule, name, value)
        await db.commit()
        count = await db.scalar(select(func.count(StockItem.id)).where(
            StockItem.lot_id == lot.id, StockItem.is_sold.is_(False), StockItem.order_id.is_(None)))
        return lot_data(lot, count)


class Mode(Payload):
    dry_run: bool


@router.patch("/scheduler/dry-run")
async def set_mode(body: Mode, scheduler: Scheduler):
    await scheduler.set_dry_run(body.dry_run)
    return scheduler.status()


@router.post("/repricer/run-now")
async def run_now(account: Account, scheduler: Scheduler):
    if scheduler.price_lock.locked():
        raise HTTPException(409, "Дождитесь завершения текущей операции")
    async with scheduler.price_lock:
        decisions = await scheduler.repricer.run_account_cycle(account.id, dry_run=scheduler.dry_run)
        return {"checked": len(decisions), "updated": sum(d.applied for d in decisions),
                "simulated": sum(d.action == "dry_run" for d in decisions)}


@router.get("/analytics/summary")
async def summary(account: Account, scheduler: Scheduler,
                  period: Literal["today", "7d", "30d", "all"] = "7d"):
    return (await scheduler.analytics.get_summary(account.id, period)).to_dict()


@router.get("/orders")
async def orders(account: Account, db: DB, limit: int = Query(50, ge=1, le=500)):
    rows = await db.execute(select(Order, Lot.title).outerjoin(
        Lot, (Lot.id == Order.lot_id) & (Lot.account_id == account.id)
    ).where(Order.account_id == account.id).order_by(Order.created_at.desc(), Order.id.desc()).limit(limit))
    return [{**fields(o, "id fp_order_id lot_id title buyer_username quantity currency buyer_paid "
                      "seller_payout cost_snapshot needs_human review_rating review_draft status created_at completed_at"),
             "lot_title": title,
             "net_profit": order_profit(o) if o.status.lower() in REVENUE_STATUSES else None}
            for o, title in rows]


@router.get("/chats")
async def chats(account: Account, db: DB):
    rows = await db.scalars(select(ChatThread).where(ChatThread.account_id == account.id)
                            .order_by(ChatThread.last_message_at.desc(), ChatThread.id.desc()))
    return [fields(t, "id buyer_username last_message_text last_message_at unread_count needs_human ai_draft ai_draft_meta") for t in rows]


@router.get("/chats/{thread_id}/messages")
async def messages(thread_id: int, account: Account, db: DB):
    await owned(db, ChatThread, thread_id, account)
    rows = await db.scalars(select(ChatMessage).where(
        ChatMessage.account_id == account.id, ChatMessage.thread_id == thread_id
    ).order_by(func.coalesce(ChatMessage.sent_at, ChatMessage.created_at), ChatMessage.id))
    return [{**fields(m, "id text author_username direction sent_at created_at is_read is_system"),
             "auto": m.is_automatic or m.fp_message_id.startswith(f"auto-{account.id}-")}
            for m in rows]


class ReplyPatch(Payload):
    name: str | None = Field(None, max_length=128)
    trigger_keywords: Words = Field(default_factory=list, min_length=1)
    response_text: str = Field("", min_length=1, max_length=4000)
    priority: int = Field(0, ge=0, le=100000)
    cooldown_sec: int = Field(30, ge=0, le=31536000)
    enabled: bool = True


class ReplyCreate(ReplyPatch):
    trigger_keywords: Words = Field(min_length=1)
    response_text: str = Field(min_length=1, max_length=4000)


def reply_data(row):
    return {"id": row.id, **ReplyCreate.model_validate(row, from_attributes=True).model_dump()}


@router.get("/autoreplies")
async def replies(account: Account, db: DB):
    rows = await db.scalars(select(AutoReplyRule).where(AutoReplyRule.account_id == account.id)
                            .order_by(AutoReplyRule.priority.desc(), AutoReplyRule.id))
    return [reply_data(r) for r in rows]


@router.post("/autoreplies", status_code=201)
async def add_reply(body: ReplyCreate, account: Account, db: DB):
    row = AutoReplyRule(account_id=account.id, **body.model_dump())
    db.add(row)
    await db.commit()
    return reply_data(row)


@router.patch("/autoreplies/{rule_id}")
async def edit_reply(rule_id: int, body: ReplyPatch, account: Account, db: DB):
    row = await owned(db, AutoReplyRule, rule_id, account)
    for key, value in body.model_dump(exclude_unset=True).items():
        setattr(row, key, value)
    await db.commit()
    return reply_data(row)


@router.delete("/autoreplies/{rule_id}", status_code=204)
async def delete_reply(rule_id: int, account: Account, db: DB):
    row = await owned(db, AutoReplyRule, rule_id, account)
    await db.execute(delete(AutoReplyCooldown).where(AutoReplyCooldown.rule_id == row.id))
    await db.delete(row)
    await db.commit()


async def log_scope():
    account = await current_account()
    shared = ActivityLog.account_id.is_(None)
    return or_(shared, ActivityLog.account_id == account.id) if account else shared


@router.get("/logs")
async def logs(db: DB, limit: int = Query(100, ge=1, le=500),
               level: Literal["all", "info", "warning", "error"] = "all"):
    scope = await log_scope()
    unread = await db.scalar(select(func.count()).select_from(ActivityLog)
                             .where(scope, ActivityLog.is_read.is_(False)))
    statement = select(ActivityLog).where(scope)
    if level != "all":
        statement = statement.where(func.lower(ActivityLog.level) == level)
    rows = await db.scalars(statement.order_by(ActivityLog.id.desc()).limit(limit))
    return {"unread_count": unread, "items": [
        fields(row, "id level event_type message created_at is_read") for row in rows
    ]}


@router.post("/logs/read-all")
async def read_all(db: DB):
    await db.execute(update(ActivityLog).where(await log_scope()).values(is_read=True))
    await db.commit()
    return {"unread_count": 0}


@router.post("/account/live-probe")
async def live_probe(account: Account, scheduler: Scheduler):
    from app.funpay.probe import LiveProbe

    async with scheduler.sync_lock, aclosing(build_client_for_account(account)) as client:
        return await LiveProbe(client).run()
