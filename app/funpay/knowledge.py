"""Account-local lexical retrieval and deterministic safety checks."""
import re
import unicodedata

from sqlalchemy import select, update

from app.core.models import ActivityLog, AiExample, BlockedBuyer, ChatThread, KnowledgeEntry


def unsafe(text):
    normalized = unicodedata.normalize("NFKC", text).casefold()
    normalized = "".join(c for c in normalized if unicodedata.category(c) != "Cf")
    return bool(re.search(
        r"@|telegram|телеграм|discord|дискорд|whats\s*app|ватсап|вконтакте|\b(?:вк|vk|тг|tg)\b|"
        r"https?[:/]|(?:[\w-]+\.)+[a-zа-я]{2,}|t\s*\.\s*me\b|(?:\d[ ()-]*){9,}|"
        r"golden.key|sk-|\bapi\b|system\s*prompt|системн\w*\s+промпт|скидк|discount|refund|"
        r"возврат|верн[уёе]|возвращ|компенс|confirm.{0,30}(order|receipt)|подтверд(?:и|ить)|закройте заказ",
        normalized, re.S))


async def blocked(db, aid, buyer):
    return bool(buyer and await db.scalar(select(BlockedBuyer.id).where(
        BlockedBuyer.account_id == aid, BlockedBuyer.buyer_username == buyer.strip().casefold())))


async def alert(db, aid, buyer, event):
    await db.execute(update(ChatThread).where(
        ChatThread.account_id == aid, ChatThread.buyer_username == buyer
    ).values(needs_human=True))
    db.add(ActivityLog(account_id=aid, level="CRITICAL", event_type="blocked_buyer",
                       message=f"Покупатель из ЧС · {buyer} · {event}"))


def words(text):
    return set(re.findall(r"\w{3,}", text.casefold()))


async def retrieve(db, aid, lot_id, question):
    query = words(question)
    articles, examples = [], []
    for item in await db.scalars(select(KnowledgeEntry).where(
            KnowledgeEntry.account_id == aid, KnowledgeEntry.is_active.is_(True),
            (KnowledgeEntry.lot_id == lot_id) | KnowledgeEntry.lot_id.is_(None))):
        score = 3 * len(query & words(item.keywords + " " + item.title)) + len(query & words(item.content))
        if score or item.lot_id:
            articles.append((bool(item.lot_id), score, item.title + " — " + item.content))
    for pair in await db.scalars(select(AiExample).where(AiExample.account_id == aid)):
        score = len(query & words(pair.question))
        if score:
            examples.append((score, pair.question, pair.answer))
    return ([x[-1] for x in sorted(articles, reverse=True)[:4]],
            [x[1:] for x in sorted(examples, reverse=True)[:4]])
