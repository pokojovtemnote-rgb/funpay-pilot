from time import perf_counter

from fastapi import APIRouter, HTTPException
from pydantic import Field, field_validator
from sqlalchemy import delete, func, select, update

from app.core.backup import backup, backups
from app.core.database import get_session_factory
from app.core.models import AiExample, AiMetric, BlockedBuyer, CopilotMessage, KnowledgeEntry, Lot
from app.funpay.ai_copilot import ask, attention, execute
from app.funpay.ai_responder import AiResponder, AiUnavailable, validate_knowledge
from app.funpay.knowledge import blocked
from app.funpay.order_context import redact_references
from app.web.ai import settings_for, UNAVAILABLE
from app.web.api import Account, DB, Payload, Scheduler, fields, owned

router = APIRouter(prefix="/api")


@router.post("/system/backup")
async def snapshot():
    try:
        return {"name": await backup()}
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


@router.get("/system/backups")
async def copies():
    return await backups()


@router.get("/attention")
async def issues(account: Account, db: DB):
    return await attention(db, account.id)


class Block(Payload):
    buyer_username: str = Field(min_length=1, max_length=128)
    reason: str = Field("", max_length=500)


@router.get("/blacklist")
async def blacklist(account: Account, db: DB):
    return list(await db.scalars(select(BlockedBuyer).where(BlockedBuyer.account_id == account.id)))


@router.post("/blacklist")
async def block(body: Block, account: Account, db: DB):
    if not await blocked(db, account.id, body.buyer_username):
        db.add(BlockedBuyer(account_id=account.id, buyer_username=body.buyer_username.casefold(),
                            reason=body.reason))
        await db.commit()
    return {"ok": True}


@router.delete("/blacklist")
async def unblock(account: Account, db: DB, buyer_username: str):
    await db.execute(delete(BlockedBuyer).where(BlockedBuyer.account_id == account.id,
                     BlockedBuyer.buyer_username == buyer_username.casefold()))
    await db.commit()
    return {"ok": True}


class Article(Payload):
    lot_id: int | None = None
    title: str = Field(min_length=1, max_length=150)
    content: str = Field(min_length=1, max_length=4000)
    keywords: str = Field("", max_length=300)
    is_active: bool = True
    _check = field_validator("title", "content", "keywords")(validate_knowledge)


class Example(Payload):
    question: str = Field(min_length=1, max_length=2000)
    answer: str = Field(min_length=1, max_length=2000)
    _check = field_validator("question", "answer")(validate_knowledge)


@router.post("/ai/knowledge")
async def article(body: Article, db: DB, account: Account):
    if body.lot_id is not None:
        await owned(db, Lot, body.lot_id, account)
    row = KnowledgeEntry(account_id=account.id, **body.model_dump())
    db.add(row)
    await db.commit()
    return row


@router.put("/ai/knowledge/{key}")
async def edit_article(key: int, body: Article, db: DB, account: Account):
    row = await owned(db, KnowledgeEntry, key, account)
    if body.lot_id is not None:
        await owned(db, Lot, body.lot_id, account)
    for name, value in body.model_dump().items():
        setattr(row, name, value)
    await db.commit()
    return row


@router.post("/ai/examples")
async def example(body: Example, db: DB, account: Account):
    db.add(AiExample(account_id=account.id, question=redact_references(body.question),
                     answer=redact_references(body.answer)))
    await db.commit()
    return {"ok": True}


@router.post("/ai/ping")
async def ping(account: Account, db: DB):
    config = await settings_for(account, db)
    start = perf_counter()
    try:
        await AiResponder(get_session_factory()).complete(config, [{"role": "user", "content": "OK?"}])
    except AiUnavailable:
        raise HTTPException(502, UNAVAILABLE) from None
    return {"model": config.model_name, "latency_ms": round((perf_counter()-start)*1000)}


@router.get("/ai/stats")
async def stats(account: Account, db: DB):
    sent, drafts, human, latency, tokens = (await db.execute(select(
        func.count().filter(AiMetric.outcome == "sent"), func.count().filter(AiMetric.outcome != "sent"),
        func.count().filter(AiMetric.outcome == "human"), func.avg(AiMetric.latency_ms),
        func.sum(AiMetric.tokens)).where(AiMetric.account_id == account.id))).one()
    return dict(auto_sent=sent, drafts=drafts, needs_human=human,
                average_latency_ms=round(latency or 0), tokens=tokens)


class Prompt(Payload):
    question: str = Field(min_length=1, max_length=2000)
    _check = field_validator("question")(validate_knowledge)


class Decision(Payload):
    id: int
    confirm: bool = Field(strict=True)


@router.get("/ai/copilot")
async def history(account: Account, db: DB):
    rows = await db.scalars(select(CopilotMessage).where(CopilotMessage.account_id == account.id)
                            .order_by(CopilotMessage.id.desc()).limit(50))
    return list(reversed([fields(r, "id role text pending") for r in rows]))


@router.post("/ai/copilot")
async def copilot(body: Prompt, account: Account, db: DB, scheduler: Scheduler):
    answer, action = await ask(db, account, scheduler, await settings_for(account, db), body.question)
    result = CopilotMessage(account_id=account.id, role="assistant", text=answer,
                            proposal=action, pending=bool(action))
    db.add_all([CopilotMessage(account_id=account.id, role="owner", text=body.question), result])
    await db.commit()
    return fields(result, "id role text pending proposal")


@router.post("/ai/copilot/execute")
async def decide(body: Decision, account: Account, db: DB, scheduler: Scheduler):
    async with scheduler.price_lock:
        action = await db.scalar(update(CopilotMessage).where(
            CopilotMessage.account_id == account.id, CopilotMessage.id == body.id,
            CopilotMessage.pending.is_(True)
        ).values(pending=False).returning(CopilotMessage.proposal))
        if not action:
            raise HTTPException(409, "Предложение недоступно")
        if body.confirm:
            await execute(db, account, scheduler, action)
        await db.commit()
        return {"executed": body.confirm}


def library_model(section):
    if section not in ("knowledge", "examples"):
        raise HTTPException(404)
    return KnowledgeEntry if section == "knowledge" else AiExample


@router.get("/ai/{section}")
async def library(section: str, account: Account, db: DB):
    model = library_model(section)
    return list(await db.scalars(select(model).where(model.account_id == account.id)))


@router.delete("/ai/{section}/{key}")
async def forget(section: str, key: int, account: Account, db: DB):
    await db.delete(await owned(db, library_model(section), key, account))
    await db.commit()
    return {"ok": True}
