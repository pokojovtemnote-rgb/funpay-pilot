"""Seller-side lot raising. Share category cooldown between manual and timed runs."""
import asyncio
from contextlib import aclosing
from datetime import timedelta

from sqlalchemy import select, update

from app.core.models import ActivityLog, Lot, utcnow
from app.funpay.client_factory import build_client_for_account
from app.funpay.exceptions import FunPayAuthError, FunPayError, FunPayRateLimitError
from app.funpay.repricer import _to_minor


async def radar(account, lot):
    async with aclosing(build_client_for_account(account)) as client:
        rows = await client.get_subcategory_lots(int(lot.subcategory_id))
    competitors = [
        {"title": r.title, "seller": r.seller_username, "price": _to_minor(r.price)}
        for r in rows if r.price > 0 and str(r.lot_id) != lot.fp_lot_id
        and str(r.seller_id) != account.fp_user_id
        and r.seller_username.casefold() != (account.fp_username or "").casefold()
    ]
    return sorted(competitors, key=lambda r: r["price"])[:5]


class Bumper:
    def __init__(self, factory):
        self.factory = factory
        self.lock = asyncio.Lock()

    async def run(self, account_id, client, *, automatic=False, lot_id=None):
        result = dict(raised=0, cooldown=0, skipped=0, failed=0)
        async with self.lock:
            async with self.factory() as db:
                lots = list(await db.scalars(select(Lot).where(Lot.account_id == account_id)))
            groups = {}
            for lot in lots:
                if (lot.is_active and (not automatic or lot.auto_bump_enabled)
                        and (lot_id is None or lot.id == lot_id)):
                    groups.setdefault(lot.subcategory_id, lot.category_id)
            for node, game in groups.items():
                same = [lot for lot in lots if lot.subcategory_id == node]
                if any(l.next_bump_at and l.next_bump_at.replace(tzinfo=None) >
                       utcnow().replace(tzinfo=None) for l in same):
                    result["skipped"] += 1
                    continue
                level = "INFO"
                try:
                    if not game:
                        game = await client.get_game_id(node)
                    wait = await client.raise_lots(node_id=node, game_id=game)
                    result["cooldown" if wait else "raised"] += 1
                    message = (f"Подкатегория {node} · ожидание {wait} с" if wait
                               else f"Лоты подкатегории {node} подняты")
                    # If FunPay gives no timer after success, wait four hours.
                    seconds = wait or 14400
                except (FunPayAuthError, FunPayRateLimitError):
                    raise
                except (FunPayError, ValueError):
                    result["failed"] += 1
                    seconds = 900
                    level = "WARNING"
                    message = f"Не удалось поднять лоты {node}. Проверьте ID игры и доступ."
                async with self.factory() as db:
                    await db.execute(update(Lot).where(
                        Lot.account_id == account_id, Lot.subcategory_id == node
                    ).values(category_id=game, next_bump_at=utcnow() + timedelta(seconds=seconds)))
                    db.add(ActivityLog(account_id=account_id, level=level,
                                       event_type="lot_bump", message=message))
                    await db.commit()
        return result
