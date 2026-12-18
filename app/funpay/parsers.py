from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup, Tag

from app.funpay.exceptions import FunPayAuthError, FunPayParseError


@dataclass(frozen=True, slots=True)
class FunPayProfile:
    user_id: str
    username: str
    balance: float
    locale: str
    csrf_token: str = field(repr=False)
    active_sales: int
    active_purchases: int


@dataclass(frozen=True, slots=True)
class FunPayLot:
    lot_id: str
    seller_username: str
    seller_id: str
    title: str
    price: float
    is_online: bool


@dataclass(frozen=True, slots=True)
class FunPayOrder:
    order_id: str
    title: str
    buyer_username: str
    seller_payout: float
    status: str
    date_text: str | None = None
    buyer_paid: float | None = None
    lot_id: str | None = None
    quantity: int = 1
    buyer_id: str | None = None
    review_rating: int | None = None

    @property
    def amount(self):
        return self.quantity


@dataclass(frozen=True, slots=True)
class OfferEditForm:
    action: str
    fields: list[tuple[str, str]] = field(repr=False)


@dataclass(frozen=True, slots=True)
class FunPayChatThread:
    chat_id: str
    node: str
    buyer_username: str
    last_message: str
    unread: bool
    last_message_id: str | None = None
    buyer_id: str | None = None


@dataclass(frozen=True, slots=True)
class FunPayChatMessage:
    message_id: str
    chat_id: str
    author_id: str
    author_username: str | None
    text: str
    direction: str
    is_incoming: bool
    is_system: bool


@dataclass(frozen=True, slots=True)
class FunPayChatHistory:
    chat_id: str
    buyer_username: str
    buyer_id: str | None
    messages: list[FunPayChatMessage]


def _make_soup(html: str) -> BeautifulSoup:
    if not isinstance(html, str) or not html.strip():
        raise FunPayParseError("FunPay returned an empty page")
    return BeautifulSoup(html, "html.parser")


def _parse_app_data(soup: BeautifulSoup) -> dict[str, Any]:
    body = soup.find("body")
    if body is None or not body.has_attr("data-app-data"):
        raise FunPayParseError("Page has no body[data-app-data]")
    raw = body.get("data-app-data")
    if not isinstance(raw, str) or not raw.strip():
        raise FunPayParseError("body[data-app-data] is empty")
    try:
        data = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        raise FunPayParseError("body[data-app-data] is not valid JSON") from None
    if not isinstance(data, dict):
        raise FunPayParseError("body[data-app-data] must be a JSON object")
    return data


def parse_money(value: str | None) -> float:
    """Преобразовать сумму FunPay вида «1 234,56 ₽» в float."""
    if value is None:
        raise FunPayParseError("Money value is missing")
    raw = str(value).replace("\xa0", " ").replace("\u202f", " ").strip()
    cleaned = re.sub(r"[^0-9,.\-]", "", raw)
    if not cleaned or cleaned in {"-", ".", ",", "-.", "-,"}:
        raise FunPayParseError("Money value is empty or malformed")

    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        head, _, tail = cleaned.rpartition(",")
        cleaned = head.replace(",", "") + ("." + tail if tail else "")
    elif cleaned.count(".") > 1:
        head, _, tail = cleaned.rpartition(".")
        if 1 <= len(tail) <= 2:
            cleaned = head.replace(".", "") + "." + tail
        else:
            cleaned = cleaned.replace(".", "")

    try:
        amount = float(cleaned)
    except ValueError:
        raise FunPayParseError("Money value is malformed") from None
    if not math.isfinite(amount) or amount < 0:
        raise FunPayParseError("Money value must be finite and non-negative")
    return amount


def _parse_non_negative_float(value: str | None) -> float:
    if value is None or not str(value).strip():
        raise FunPayParseError("Price value is missing")
    try:
        amount = float(str(value).strip())
    except ValueError:
        raise FunPayParseError("Price value is malformed") from None
    if not math.isfinite(amount) or amount < 0:
        raise FunPayParseError("Price value must be finite and non-negative")
    return amount


def _badge_count(soup: BeautifulSoup, selector: str) -> int:
    element = soup.select_one(selector)
    if element is None:
        return 0
    match = re.search(r"\d+", element.get_text(" ", strip=True))
    return int(match.group(0)) if match else 0


def parse_profile(html: str) -> FunPayProfile:
    soup = _make_soup(html)
    data = _parse_app_data(soup)

    if "userId" not in data:
        raise FunPayParseError("data-app-data has no userId")
    raw_user_id = data.get("userId")
    user_id = "" if raw_user_id is None else str(raw_user_id).strip()
    if user_id in {"", "0"} or user_id.lower() in {"none", "null"}:
        raise FunPayAuthError("FunPay session is not authenticated")

    username_el = soup.select_one(".user-link-name")
    username = username_el.get_text(" ", strip=True) if username_el is not None else ""
    if not username:
        # Если разметка профиля отсутствует, это либо гостевая страница, либо поломка.
        if soup.select_one(".content-account-login") is not None:
            raise FunPayAuthError("FunPay session is not authenticated")
        raise FunPayParseError("User profile name is missing")

    balance_el = soup.select_one(".badge-balance")
    if balance_el is None:
        raise FunPayParseError("User balance is missing")
    balance = parse_money(balance_el.get_text(" ", strip=True))

    csrf_raw = data.get("csrf-token", data.get("csrf_token"))
    if csrf_raw is None or not isinstance(csrf_raw, str) or not csrf_raw.strip():
        raise FunPayParseError("data-app-data has no csrf token")
    locale = str(data.get("locale") or "ru")

    return FunPayProfile(
        user_id=user_id,
        username=username,
        balance=balance,
        locale=locale,
        csrf_token=csrf_raw.strip(),
        active_sales=_badge_count(soup, ".badge-trade"),
        active_purchases=_badge_count(soup, ".badge-orders"),
    )


def _extract_lot_id(anchor: Tag) -> str:
    for attr in ("data-id", "data-offer"):
        value = anchor.get(attr)
        if isinstance(value, str) and value.strip():
            return value.strip()
    href = anchor.get("href")
    if isinstance(href, str) and href.strip():
        parsed = urlparse(href)
        query = parse_qs(parsed.query)
        for key in ("id", "offer"):
            values = query.get(key)
            if values and values[0].strip():
                return values[0].strip()
        match = re.search(r"/lots/offer/(\d+)", parsed.path)
        if match:
            return match.group(1)
    raise FunPayParseError("Lot item has no lot id")


def _extract_user_id(anchor: Tag) -> str:
    value = anchor.get("data-user")
    if isinstance(value, str) and value.strip():
        return value.strip()
    candidates: list[str] = []
    for element in anchor.select(".media-user-name [data-href], .media-user-name [href], a[href*='/users/']"):
        href = element.get("data-href") or element.get("href")
        if isinstance(href, str):
            candidates.append(href)
    href = anchor.get("href")
    if isinstance(href, str):
        candidates.append(href)
    for candidate in candidates:
        match = re.search(r"/users/(\d+)", candidate)
        if match:
            return match.group(1)
    return ""


def _extract_seller_name(anchor: Tag) -> str:
    for selector in (
        ".media-user-name .p-username",
        ".media-user-name",
        ".p-username",
    ):
        element = anchor.select_one(selector)
        if element is not None:
            text = element.get_text(" ", strip=True)
            if text:
                return text
    return ""


def _lot_is_online(anchor: Tag) -> bool:
    raw_online = anchor.get("data-online")
    if isinstance(raw_online, str):
        normalized = raw_online.strip().lower()
        if normalized in {"1", "true", "yes", "online"}:
            return True
        if normalized in {"0", "false", "no", "offline"}:
            return False

    status = anchor.select_one(".media-user-status")
    if status is None:
        return False
    classes = {str(item).lower() for item in (status.get("class") or [])}
    text = status.get_text(" ", strip=True).lower()
    if "text-success" in classes or "text-danger" in classes:
        return "text-success" in classes and "offline" not in text and "оффлайн" not in text
    if "offline" in text or "оффлайн" in text or "не в сети" in text:
        return False
    return "online" in text or "онлайн" in text


@dataclass(frozen=True, slots=True)
class SellerLot:
    lot_id: str
    subcategory_id: str
    title: str
    price: float
    game_id: str | None = None
    description: str = ""


def _known_empty(container: Tag | None) -> bool:
    if container is None:
        return False
    if container.find(True) is None and not container.get_text(strip=True):
        return True
    marker = container.select_one(".empty, .no-items, .empty-state, .tc-empty")
    if marker is not None and not container.select_one("a.tc-item, [data-id], .tc-price"):
        return True
    return container.get_text(" ", strip=True).casefold().rstrip(".") in {
        "нет предложений", "предложений нет", "нет заказов", "нет сообщений",
        "no offers", "no orders", "no messages",
    }


def parse_seller_lots(html: str) -> list[SellerLot]:
    """На странице продавца подкатегория указана в заголовке группы."""
    soup = _make_soup(html)
    groups = soup.select(".offer-list")
    if not groups:
        raise FunPayParseError("Missing seller offer list")
    if soup.select_one('.offer-list .pagination, .offer-list .load-more, '
                       '.offer-list [data-load-more], a[rel="next"][href*="/users/"]'):
        raise FunPayParseError("Incomplete seller offer list")
    result = {}
    for group in groups:
        section = group.select_one('a:not(.tc-item)[href*="/lots/"], a:not(.tc-item)[href*="/chips/"]')
        try:
            path = urlparse(section["href"]).path if section else ""
        except ValueError:
            raise FunPayParseError("Invalid group link") from None
        if "/chips/" in path:
            continue
        if not group.select_one("a.tc-item") and not _known_empty(group):
            raise FunPayParseError("Unrecognized seller offer list")
        match = re.search(r"/lots/(\d+)(?:/|$)", path)
        for row in group.select("a.tc-item"):
            sub = row.get("data-subcategory") or (match and match[1])
            title = row.select_one(".tc-desc-text") or row.select_one(".tc-desc")
            price = row.select_one(".tc-price")
            lot_id = _extract_lot_id(row)
            if (not sub or not str(sub).isdigit() or not title or not title.get_text(strip=True)
                    or not price or not lot_id.isdigit()):
                raise FunPayParseError("Malformed seller offer")
            if re.search(r"[$€]|USD|EUR", price.get_text(), re.I):
                raise FunPayParseError("Expected RUB")
            amount = parse_money(price.get("data-s") or price.get_text(strip=True))
            game = row.get("data-game-id") or group.get("data-game-id")
            if not game and section:
                game = section.get("data-game-id")
            details = row.select_one(".tc-desc-description, .offer-description")
            result[lot_id] = SellerLot(
                lot_id, str(sub), title.get_text(" ", strip=True), amount,
                str(game) if game and str(game).isdigit() else None,
                details.get_text(" ", strip=True) if details else "",
            )
    return list(result.values())


def parse_lots(html: str) -> list[FunPayLot]:
    soup = _make_soup(html)
    anchors = soup.select("a.tc-item")
    if not anchors:
        groups = soup.select(".offer-list")
        if groups and all(_known_empty(group) for group in groups):
            return []
        raise FunPayParseError("Page has no lot list")

    result: list[FunPayLot] = []
    for anchor in anchors:
        lot_id = _extract_lot_id(anchor)

        title_el = anchor.select_one(".tc-desc-text")
        if title_el is None:
            title_el = anchor.select_one(".tc-desc")
        title = title_el.get_text(" ", strip=True) if title_el is not None else ""
        if not title:
            raise FunPayParseError("Lot item has no title")

        price_el = anchor.select_one(".tc-price")
        if price_el is None:
            raise FunPayParseError("Lot item has no price")
        if re.search(r"[$€]|USD|EUR", price_el.get_text(), re.I):
            raise FunPayParseError("Expected RUB")
        data_price = price_el.get("data-s")
        if isinstance(data_price, str) and data_price.strip():
            price = _parse_non_negative_float(data_price)
        else:
            price = parse_money(price_el.get_text(" ", strip=True))

        seller_username = _extract_seller_name(anchor)
        if not seller_username:
            raise FunPayParseError("Lot item has no seller name")
        seller_id = _extract_user_id(anchor)

        result.append(
            FunPayLot(
                lot_id=lot_id,
                seller_username=seller_username,
                seller_id=seller_id,
                title=title,
                price=price,
                is_online=_lot_is_online(anchor),
            )
        )
    return result


def parse_offer_edit_form(html: str, *, check_hidden=False) -> OfferEditForm:
    soup = _make_soup(html)
    candidates = [form for form in soup.find_all("form")
                  if "form-offer-editor" in form.get("class", [])
                  or form.select_one('input[name="offer_id"]') is not None]
    if len(candidates) != 1:
        raise FunPayParseError("Missing or ambiguous offer form")
    form = candidates[0]
    action = str(form.get("action") or "").strip()
    if (str(form.get("method", "")).lower() != "post" or action not in
            {"/lots/offerSave", "https://funpay.com/lots/offerSave", "offerSave"}):
        raise FunPayParseError("Unexpected offer form target")
    action = "/lots/offerSave"
    fields: list[tuple[str, str]] = []

    for tag in form.find_all(["input", "textarea", "select"]):
        name = tag.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        name = name.strip()
        if tag.has_attr("disabled"):
            continue

        if tag.name == "input":
            input_type = str(tag.get("type") or "text").strip().lower()
            if input_type in {"submit", "button", "reset", "file", "image"}:
                continue
            if input_type in {"checkbox", "radio"}:
                if not tag.has_attr("checked"):
                    continue
                value = tag.get("value")
                if value is None:
                    value = "on" if input_type == "checkbox" else ""
                fields.append((name, str(value)))
            else:
                value = tag.get("value")
                fields.append((name, "" if value is None else str(value)))

        elif tag.name == "textarea":
            fields.append((name, tag.get_text()))

        elif tag.name == "select":
            options = [o for o in tag.find_all("option")
                       if not o.has_attr("disabled") and not o.find_parent("optgroup", disabled=True)]
            if not options:
                continue
            selected = [option for option in options if option.has_attr("selected")]
            is_multi = tag.has_attr("multiple")
            chosen = selected if is_multi else (selected[:1] or options[:1])
            for option in chosen:
                value = option.get("value")
                if value is None:
                    value = option.get_text(" ", strip=True)
                fields.append((name, str(value)))

    hidden = {"csrf_token", "offer_id", "node_id", "form_created_at"}
    if check_hidden:
        for key in sorted(hidden):
            if not form.select_one(f'input[type="hidden"][name="{key}"]'):
                raise FunPayParseError(f"Missing hidden offer field: {key}")
    required = hidden | {"amount", "offer_desc"}
    for key in required:
        values = [value for name, value in fields if name == key]
        if len(values) != 1 or not values[0].strip():
            raise FunPayParseError("Missing or ambiguous offer metadata")
    prices = [v for k, v in fields if k in {"price", "fields[price]"}]
    if len(prices) != 1 or not prices[0].strip() or any(k == "deleted" for k, _ in fields):
        raise FunPayParseError("Unsafe price or deletion fields")
    if any(tag.has_attr("disabled") for tag in form.select("[name^='fields[']")):
        raise FunPayParseError("Disabled offer attributes")
    return OfferEditForm(action=action, fields=fields)


def parse_orders(html: str, limit: int = 50) -> list[FunPayOrder]:
    if limit < 0:
        raise ValueError("limit must be non-negative")
    soup = _make_soup(html)
    anchors = soup.select("a.tc-item")
    if not anchors:
        if _known_empty(soup.select_one(".orders-list")):
            return []
        raise FunPayParseError("Page has no orders list")
    if limit == 0:
        return []

    result: list[FunPayOrder] = []
    for anchor in anchors[:limit]:
        order_el = anchor.select_one(".tc-order")
        order_id = order_el.get_text(" ", strip=True).lstrip("#").strip() if order_el is not None else ""
        if not order_id:
            raw_id = anchor.get("data-id")
            if isinstance(raw_id, str):
                order_id = raw_id.strip().lstrip("#")
        if not order_id:
            href = anchor.get("href")
            if isinstance(href, str):
                match = re.search(r"/orders/([^/?#]+)", href)
                if match:
                    order_id = match.group(1)
        if not order_id:
            raise FunPayParseError("Order row has no order id")

        desc = anchor.select_one(".order-desc")
        if desc is None:
            raise FunPayParseError("Order row has no description")
        direct_divs = desc.find_all("div", recursive=False)
        if direct_divs:
            title = direct_divs[0].get_text(" ", strip=True)
        else:
            title = desc.get_text(" ", strip=True)
        if not title:
            raise FunPayParseError("Order row has no title")

        buyer_el = anchor.select_one(".media-user-name .p-username")
        if buyer_el is None:
            buyer_el = anchor.select_one(".media-user-name")
        if buyer_el is None:
            buyer_el = anchor.select_one(".p-username")
        buyer = buyer_el.get_text(" ", strip=True) if buyer_el is not None else ""
        if not buyer:
            raise FunPayParseError("Order row has no buyer")

        price_el = anchor.select_one(".tc-price")
        if price_el is None:
            raise FunPayParseError("Order row has no seller payout")
        seller_payout = parse_money(price_el.get_text(" ", strip=True))
        buyer_id = anchor.get("data-buyer-id")
        if not buyer_id:
            profile = anchor.select_one('.media-user-name [data-href*="/users/"], .media-user-name a[href*="/users/"]')
            if profile:
                link = profile.get("data-href") or profile.get("href") or ""
                parsed_id = re.search(r"/users/(\d+)(?:/|$)", link)
                buyer_id = parsed_id[1] if parsed_id else None
        if buyer_id and not re.fullmatch(r"[1-9][0-9]{0,18}", buyer_id):
            raise FunPayParseError("Invalid buyer ID")
        paid = anchor.get("data-buyer-paid")
        amount = anchor.select_one(".tc-amount, .tc-quantity, [data-amount]")
        raw = anchor.get("data-amount", anchor.get("data-quantity"))
        if raw is None and amount:
            raw = amount.get("data-amount") or amount.get_text(strip=True)
        quantity = re.sub(r"\s*шт\.?$", "", str(raw if raw is not None else 1).strip())
        review = anchor.select_one(".review[data-rating], [data-review-rating]")
        rating = (review.get("data-review-rating") or review.get("data-rating")) if review else anchor.get("data-review-rating")
        if not re.fullmatch(r"[1-9][0-9]{0,5}", quantity):
            raise FunPayParseError("Invalid order quantity")

        classes = {str(item).lower() for item in (anchor.get("class") or [])}
        declared = str(anchor.get("data-status") or "").strip().casefold()
        if "warning" in classes or declared == "refunded":
            status = "refunded"
        elif declared in {"dispute", "cancelled", "canceled", "pending", "closed", "completed"}:
            status = declared
        elif declared and declared != "paid":
            raise FunPayParseError("Unrecognized order status")
        else:
            status = "paid" if "info" in classes or declared == "paid" else "closed"

        date_el = anchor.select_one(".tc-date-time")
        date_text = None
        if date_el is not None:
            timestamp = date_el.select_one("time[datetime]") or date_el
            date_text = (timestamp.get("datetime") or date_el.get("data-timestamp")
                         or date_el.get_text(" ", strip=True))

        result.append(
            FunPayOrder(
                order_id=order_id,
                title=title,
                buyer_username=buyer,
                seller_payout=seller_payout,
                status=status,
                date_text=date_text,
                buyer_paid=parse_money(paid) if paid else None,
                lot_id=anchor.get("data-offer-id") or anchor.get("data-lot-id"),
                quantity=int(quantity), review_rating=int(rating) if rating in list("12345") else None,
                buyer_id=buyer_id,
            )
        )
    return result


def _extract_chat_id(anchor: Tag, node_value: str) -> str:
    for attr in ("data-id", "data-chat-id", "data-node"):
        raw = anchor.get(attr)
        if isinstance(raw, str) and raw.strip():
            return raw.strip().lstrip("#")
    href = anchor.get("href")
    if isinstance(href, str) and href.strip():
        parsed = urlparse(href)
        query = parse_qs(parsed.query)
        for key in ("node", "chat_id", "id"):
            values = query.get(key)
            if values and values[0].strip():
                return values[0].strip()
        match = re.search(r"/chat/(?:users-[\w-]+-)?(\d+)", parsed.path)
        if match:
            return match.group(1)
    if node_value:
        match = re.search(r"(\d+)$", node_value)
        if match:
            return match.group(1)
    raise FunPayParseError("Chat item has no chat id")


def parse_chat_threads(html: str) -> list[FunPayChatThread]:
    soup = _make_soup(html)
    anchors = soup.select("a.contact-item")
    if not anchors:
        if _known_empty(soup.select_one(".chat-list, .chat-sidebar")):
            return []
        raise FunPayParseError("Page has no chat list")

    threads: list[FunPayChatThread] = []
    for anchor in anchors:
        node_raw = anchor.get("data-name") or anchor.get("data-node") or ""
        node = str(node_raw).strip()
        chat_id = _extract_chat_id(anchor, node)
        if not node:
            node = chat_id

        name_el = anchor.select_one(".media-user-name")
        buyer_username = name_el.get_text(" ", strip=True) if name_el is not None else ""

        message_el = anchor.select_one(".contact-item-message")
        last_message = message_el.get_text(" ", strip=True) if message_el is not None else ""

        classes = {str(item).lower() for item in (anchor.get("class") or [])}
        raw_unread = anchor.get("data-unread")
        unread = "unread" in classes or str(raw_unread).lower() in {"1", "true", "yes"}

        last_message_id = anchor.get("data-node-msg")
        if last_message_id is not None:
            last_message_id = str(last_message_id).strip() or None

        buyer_id: str | None = None
        link = anchor.select_one(".media-user-name a[href*='/users/']")
        if link is not None:
            href = link.get("href")
            if isinstance(href, str):
                match = re.search(r"/users/(\d+)", href)
                if match:
                    buyer_id = match.group(1)
        if buyer_id is None and re.fullmatch(r"users-\d+-(\d+)", node):
            buyer_id = node.rsplit("-", 1)[1]

        threads.append(
            FunPayChatThread(
                chat_id=chat_id,
                node=node,
                buyer_username=buyer_username,
                last_message=last_message,
                unread=unread,
                last_message_id=last_message_id,
                buyer_id=buyer_id,
            )
        )
    return threads


def _clean_message_text(value: str) -> str:
    return value.replace("\xa0", " ").strip()


def parse_chat_history(
    html: str,
    chat_id: str,
    *,
    own_user_id: str | None = None,
) -> FunPayChatHistory:
    soup = _make_soup(html)
    chat_id = str(chat_id)

    buyer_username = ""
    header = soup.select_one(".chat-header")
    if header is not None:
        name_link = header.select_one(".media-user-name a")
        if name_link is not None:
            buyer_username = name_link.get_text(" ", strip=True)
        else:
            name_el = header.select_one(".media-user-name")
            if name_el is not None:
                buyer_username = name_el.get_text(" ", strip=True)

    buyer_id: str | None = None
    header_link = soup.select_one(".chat-header .media-user-name a[href*='/users/']")
    if header_link is not None:
        href = header_link.get("href")
        if isinstance(href, str):
            match = re.search(r"/users/(\d+)", href)
            if match:
                buyer_id = match.group(1)

    items = soup.select(".chat-msg-item")
    if not items:
        items = soup.select(".chat-message")
    if not items:
        if _known_empty(soup.select_one(".chat-messages, .chat-body, .chat-content")):
            return FunPayChatHistory(
                chat_id=chat_id,
                buyer_username=buyer_username,
                buyer_id=buyer_id,
                messages=[],
            )
        raise FunPayParseError("Chat page has no messages container")

    messages: list[FunPayChatMessage] = []
    for item in items:
        message_el = item.select_one(".chat-message") or item
        raw_id = item.get("data-id") or item.get("id")
        if not raw_id:
            raw_id = message_el.get("data-id") or message_el.get("id")
        if not raw_id or not str(raw_id).strip():
            raise FunPayParseError("Chat message has no id")
        message_id = str(raw_id).strip()
        if message_id.startswith("message-"):
            message_id = message_id[len("message-") :]

        if not message_id:
            raise FunPayParseError("Empty chat message ID")
        raw_author = (
            item.get("data-author")
            or message_el.get("data-author")
            or message_el.get("data-author-id")
            or message_el.get("data-user")
            or ""
        )
        author_id = str(raw_author).strip()

        classes = {
            str(cls).lower()
            for cls in (list(item.get("class") or []) + list(message_el.get("class") or []))
        }
        is_system = "system" in classes or author_id == "0"

        text_el = item.select_one(".chat-msg-text")
        alert_el = item.select_one("[role='alert']")
        if text_el is not None:
            text = _clean_message_text(text_el.get_text("\n", strip=False))
        elif alert_el is not None:
            text = _clean_message_text(alert_el.get_text(" ", strip=True))
            is_system = True
        else:
            raise FunPayParseError("Chat message has no text")
        if not text:
            raise FunPayParseError("Chat message text is empty")

        author_username: str | None = None
        author_link = item.select_one(".media-user-name a")
        if author_link is not None:
            value = author_link.get_text(" ", strip=True)
            author_username = value or None
        else:
            author_name_el = item.select_one(".media-user-name")
            if author_name_el is not None:
                value = author_name_el.get_text(" ", strip=True)
                author_username = value or None

        if is_system:
            direction = "system"
        elif (own_user_id and author_id == str(own_user_id)) or classes & {
            "outcome", "outgoing", "self", "chat-message-self", "my", "sent"
        }:
            direction = "outgoing"
        elif classes & {"income", "incoming", "chat-message-income"}:
            direction = "incoming"
        elif own_user_id and author_id:
            direction = "incoming"
        else:
            raise FunPayParseError("Unknown chat direction")

        messages.append(
            FunPayChatMessage(
                message_id=message_id,
                chat_id=chat_id,
                author_id=author_id,
                author_username=author_username,
                text=text,
                direction=direction,
                is_incoming=direction == "incoming",
                is_system=is_system,
            )
        )

    return FunPayChatHistory(
        chat_id=chat_id,
        buyer_username=buyer_username,
        buyer_id=buyer_id,
        messages=messages,
    )
