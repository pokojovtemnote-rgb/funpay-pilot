"""Six read-only production parser checks on a dedicated client."""
import asyncio
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from time import perf_counter
from uuid import uuid4

from app.core.paths import DATA_DIR
from app.funpay.exceptions import (
    FunPayAuthError, FunPayError, FunPayParseError, FunPayRateLimitError,
)


class Structure(HTMLParser):
    """Reconstruct from a closed vocabulary. Never copy arbitrary upstream strings."""
    tags = set("html head body main header section nav aside div ul li span table tr td a form input "
               "textarea button select option label time strong small".split())
    classes = set("offer-list tc-item tc-desc tc-price tc-order order-desc tc-date-time media-user-name "
                  "contact-item contact-item-message chat-list chat-sidebar orders-list "
                  "p-username tc-desc-text badge-trade pagination load-more".split())
    fields = set("offer_id node_id form_created_at price offer_desc amount active continue".split())
    markers = set("data-app-data data-id data-user data-subcategory data-node data-s data-online "
                  "href action checked disabled selected".split())

    def __init__(self):
        super().__init__()
        self.parts = ["<!doctype html>"]

    def handle_starttag(self, tag, attrs):
        if tag not in self.tags:
            return
        attributes = []
        for key, value in attrs:
            if key in self.markers:
                attributes.append(f'{key}=""')
            elif key == "name" and value in self.fields:
                attributes.append(f'name="{value}"')
            elif key == "class":
                names = sorted(self.classes.intersection((value or "").split()))
                if names:
                    attributes.append('class="' + " ".join(names) + '"')
        self.parts.append("<" + " ".join([tag, *attributes]) + ">")

    def handle_endtag(self, tag):
        if tag in self.tags:
            self.parts.append(f"</{tag}>")


def snapshot(folder, step, html):
    parser = Structure()
    parser.feed(html)
    parser.close()
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / f"{step}-{uuid4().hex}.html"
    file.write_text("\n".join(parser.parts), encoding="utf-8")
    return file.name


class LiveProbe:
    steps = ("profile", "lots", "offerEdit", "market", "orders", "chats")

    def __init__(self, client, folder=DATA_DIR / "diagnostics"):
        self.client = client
        self.folder = folder

    async def run(self):
        client = self.client
        report = []
        client.probe_mode = True
        profile = lot = price = None
        stopped = False
        try:
            for name in self.steps:
                row = dict(step=name, status="ok", count=0, message="", elapsed_ms=0)
                report.append(row)
                if stopped or (name in ("offerEdit", "market") and lot is None):
                    row.update(status="warning", message="Проверка остановлена" if stopped
                               else "Нет доступного лота для проверки")
                    continue
                client.probe_html = None
                start = perf_counter()
                try:
                    if name == "profile":
                        profile = await client.verify_and_get_profile()
                        row["count"] = 1
                    elif name == "lots":
                        items = await client.get_seller_lots(profile=profile)
                        lot = items[0] if items else None
                        row["count"] = len(items)
                    elif name == "offerEdit":
                        try:
                            value = Decimal(str(await client.offer_price(lot.lot_id)))
                        except InvalidOperation:
                            raise FunPayParseError("Invalid offer price") from None
                        if not value.is_finite() or value <= 0:
                            raise FunPayParseError("Invalid offer price")
                        price = value
                        row["count"] = 1
                    elif name == "market":
                        offers = await client.get_subcategory_lots(int(lot.subcategory_id))
                        row["count"] = len(offers)
                        own = next((o for o in offers if str(o.lot_id) == str(lot.lot_id)), None)
                        if own and price and own.price > 0:
                            factor = Decimal(str(own.price)) / price
                            row["multiplier"] = float(round(factor, 6))
                            row["message"] = f"Витрина / выплата × {factor:.4f}"
                            if factor < 1:
                                row["status"] = "warning"
                        else:
                            row.update(status="warning", message="Нет пары цен для расчёта наценки")
                    elif name == "orders":
                        row["count"] = len(await client.get_sales_orders(pages=1))
                    else:
                        row["count"] = len(await client.get_chat_threads())
                    if not row["count"] and not row["message"]:
                        row.update(status="warning", message="Список пуст")
                except FunPayParseError as exc:
                    row.update(status="error", message=str(exc))
                    if client.probe_html is not None:
                        try:
                            row["snapshot"] = await asyncio.to_thread(
                                snapshot, self.folder, name, client.probe_html)
                        except (OSError, ValueError, AssertionError):
                            row["snapshot_error"] = True
                except (FunPayAuthError, FunPayRateLimitError) as exc:
                    stopped = True
                    row.update(status="error", message=str(exc))
                except FunPayError as exc:
                    row.update(status="error", message=str(exc))
                except Exception:
                    row.update(status="error", message="Не удалось обработать ответ")
                finally:
                    row["elapsed_ms"] = round((perf_counter() - start) * 1000)
                if name == "profile" and profile is None:
                    stopped = True
        finally:
            client.probe_html = None
            client.probe_mode = False
        return {"steps": report}
