from __future__ import annotations

import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from app.funpay.client import FunPayClient
from app.funpay.exceptions import (
    FunPayAuthError,
    FunPayBlockedError,
    FunPayParseError,
    FunPayUpdateError,
)
from app.funpay.rate_limiter import FunPayRateLimiter

FIXTURES = Path(__file__).parent / "fixtures" / "funpay"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) TestAgent/1.0"
FAKE_GOLDEN_KEY = secrets.token_hex()


def fixture_html(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def html_response(html: str, *, status_code: int = 200, headers: dict[str, str] | None = None) -> httpx.Response:
    response_headers = {"Content-Type": "text/html; charset=utf-8"}
    if headers:
        response_headers.update(headers)
    return httpx.Response(status_code, content=html.encode("utf-8"), headers=response_headers)


class RecordingLimiter(FunPayRateLimiter):
    """Rate-limiter без реальных задержек, который записывает факт прохождения запросов."""

    def __init__(self) -> None:
        super().__init__(min_delay=0, max_delay=0)
        self.limit_calls = 0
        self.keys: list[str] = []
        self.deferred: list[tuple[str, float]] = []

    @asynccontextmanager
    async def limit(self, key: str = "default"):
        self.limit_calls += 1
        self.keys.append(key)
        yield

    async def defer(self, key: str, seconds: float) -> None:
        self.deferred.append((key, seconds))


def make_client(
    handler,
    *,
    limiter: FunPayRateLimiter | None = None,
) -> FunPayClient:
    return FunPayClient(
        golden_key=FAKE_GOLDEN_KEY,
        user_agent=USER_AGENT,
        rate_limiter=limiter or RecordingLimiter(),
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.asyncio
async def test_verify_and_get_profile_parses_app_data_and_profile() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return html_response(fixture_html("home.html"))

    async with make_client(handler) as client:
        profile = await client.verify_and_get_profile()

    assert len(requests) == 1
    request = requests[0]
    assert request.method == "GET"
    assert str(request.url) == "https://funpay.com/"
    assert request.headers["user-agent"] == USER_AGENT
    assert f"golden_key={FAKE_GOLDEN_KEY}" in request.headers["cookie"]

    assert profile.user_id == "1234567"
    assert profile.username == "PilotSeller"
    assert profile.balance == pytest.approx(1234.56)
    assert profile.locale == "ru"
    assert profile.csrf_token == "csrf-test-token-001"
    assert profile.active_sales == 3
    assert profile.active_purchases == 1
    assert client.csrf_token == "csrf-test-token-001"


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id", ["0", ""])
async def test_verify_and_get_profile_rejects_missing_or_zero_user_id(user_id: str) -> None:
    html = fixture_html("home_guest.html")
    if user_id == "":
        html = html.replace('"userId":"0"', '"userId":""')

    async def handler(request: httpx.Request) -> httpx.Response:
        return html_response(html)

    async with make_client(handler) as client:
        with pytest.raises(FunPayAuthError):
            await client.verify_and_get_profile()


@pytest.mark.asyncio
async def test_verify_and_get_profile_raises_parse_error_on_broken_markup() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return html_response("<html><body>Страница без data-app-data</body></html>")

    async with make_client(handler) as client:
        with pytest.raises(FunPayParseError):
            await client.verify_and_get_profile()


@pytest.mark.asyncio
async def test_phpsessid_cookie_is_updated_automatically() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/":
            return html_response(
                fixture_html("home.html"),
                headers={"Set-Cookie": "PHPSESSID=session-after-login; Path=/; HttpOnly"},
            )
        return html_response(fixture_html("lots.html"))

    async with make_client(handler) as client:
        await client.verify_and_get_profile()
        await client.get_subcategory_lots(146)

    assert len(requests) == 2
    cookie_header = requests[1].headers["cookie"]
    assert "PHPSESSID=session-after-login" in cookie_header
    assert f"golden_key={FAKE_GOLDEN_KEY}" in cookie_header


@pytest.mark.asyncio
async def test_get_subcategory_lots_parses_offers_and_seller_data() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return html_response(fixture_html("lots.html"))

    async with make_client(handler) as client:
        lots = await client.get_subcategory_lots(146)

    assert len(requests) == 1
    assert requests[0].method == "GET"
    assert requests[0].url.path == "/lots/146/"
    assert len(lots) == 2

    first = lots[0]
    assert first.lot_id == "61000001"
    assert first.seller_username == "FastSeller"
    assert first.seller_id == "555001"
    assert first.title == "Steam аккаунт 30 дней EU"
    assert first.price == pytest.approx(99.5)
    assert first.is_online is True

    second = lots[1]
    assert second.lot_id == "61000002"
    assert second.seller_username == "SlowSeller"
    assert second.seller_id == "555002"
    assert second.title == "Steam аккаунт 7 дней EU"
    assert second.price == pytest.approx(45.0)
    assert second.is_online is False


@pytest.mark.asyncio
async def test_get_subcategory_lots_raises_on_malformed_item_instead_of_empty_result() -> None:
    malformed = """
    <html><body>
      <div class="offer-list">
        <a class="tc-item" href="/lots/offer?id=1" data-id="1" data-user="10" data-online="1">
          <div class="media-user-name">BrokenSeller</div>
          <div class="tc-desc-text">Лот без цены</div>
        </a>
      </div>
    </body></html>
    """

    async def handler(request: httpx.Request) -> httpx.Response:
        return html_response(malformed)

    async with make_client(handler) as client:
        with pytest.raises(FunPayParseError):
            await client.get_subcategory_lots(146)


@pytest.mark.asyncio
async def test_update_lot_price_preserves_all_form_fields_and_replaces_only_price() -> None:
    requests: list[httpx.Request] = []
    limiter = RecordingLimiter()

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/lots/offerEdit":
            return html_response(fixture_html("offer_edit.html"))
        if request.url.path == "/lots/offerSave":
            return httpx.Response(200, json={"success": True})
        return httpx.Response(404)

    async with make_client(handler, limiter=limiter) as client:
        await client.update_lot_price(61000001, 89.0)

    assert len(requests) == 2
    edit_request, save_request = requests

    assert edit_request.method == "GET"
    assert edit_request.url.path == "/lots/offerEdit"
    assert edit_request.url.params["offer"] == "61000001"

    assert save_request.method == "POST"
    assert save_request.url.path == "/lots/offerSave"
    form = parse_qs(save_request.content.decode("utf-8"), keep_blank_values=True)
    flattened = {key: values[-1] for key, values in form.items()}

    assert flattened["csrf_token"] == "csrf-edit-token-777"
    assert flattened["form_created_at"] == "1765900000"
    assert flattened["node_id"] == "146"
    assert flattened["offer_id"] == "61000001"
    assert flattened["offer_desc"] == "Аккаунт Steam, регион EU. Подробности в чате."
    assert flattened["fields[server]"] == "2"
    assert flattened["fields[type]"] == "10"
    assert flattened["amount"] == "5"
    assert flattened["active"] == "on"
    assert flattened["auto_delivery"] == "1"
    assert "deleted" not in flattened
    assert flattened["price"] == "89"

    assert limiter.limit_calls == 2


@pytest.mark.asyncio
async def test_update_lot_price_raises_when_offer_save_reports_error() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/lots/offerEdit":
            return html_response(fixture_html("offer_edit.html"))
        return httpx.Response(200, json={"success": False, "error": "Цена ниже минимальной"})

    async with make_client(handler) as client:
        with pytest.raises(FunPayUpdateError):
            await client.update_lot_price(61000001, 1.0)

    assert len(requests) == 2
    assert requests[-1].method == "POST"


@pytest.mark.asyncio
async def test_update_lot_price_raises_parse_error_if_price_field_missing() -> None:
    requests: list[httpx.Request] = []
    broken_form = """
    <html><body>
      <form class="form-offer-editor" method="post" action="/lots/offerSave">
        <input type="hidden" name="offer_id" value="61000001">
        <input type="hidden" name="csrf_token" value="csrf-token">
        <textarea name="offer_desc">Без поля цены</textarea>
      </form>
    </body></html>
    """

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return html_response(broken_form)

    async with make_client(handler) as client:
        with pytest.raises(FunPayParseError):
            await client.update_lot_price(61000001, 120.0)

    assert len(requests) == 1
    assert requests[0].method == "GET"


@pytest.mark.asyncio
async def test_get_sales_orders_parses_orders_and_statuses() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return html_response(fixture_html("orders_trade.html"))

    async with make_client(handler) as client:
        orders = await client.get_sales_orders()

    assert len(requests) == 1
    assert requests[0].method == "GET"
    assert requests[0].url.path == "/orders/trade"
    assert len(orders) == 3

    first = orders[0]
    assert first.order_id == "ABC12345"
    assert first.title == "Steam аккаунт 30 дней EU"
    assert first.buyer_username == "BuyerOne"
    assert first.seller_payout == pytest.approx(950.0)
    assert first.status == "closed"

    second = orders[1]
    assert second.order_id == "XYZ67890"
    assert second.title == "Steam аккаунт 7 дней EU"
    assert second.buyer_username == "BuyerTwo"
    assert second.seller_payout == pytest.approx(1150.5)
    assert second.status == "paid"

    third = orders[2]
    assert third.order_id == "RET00001"
    assert third.title == "Steam аккаунт 30 дней EU"
    assert third.buyer_username == "BuyerThree"
    assert third.seller_payout == pytest.approx(500.0)
    assert third.status == "refunded"


@pytest.mark.asyncio
async def test_get_sales_orders_respects_limit() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return html_response(fixture_html("orders_trade.html"))

    async with make_client(handler) as client:
        orders = await client.get_sales_orders(limit=2)

    assert [order.order_id for order in orders] == ["ABC12345", "XYZ67890"]


@pytest.mark.asyncio
async def test_get_sales_orders_raises_on_broken_order_row() -> None:
    broken = """
    <html><body>
      <div class="orders-list">
        <a class="tc-item" href="https://funpay.com/orders/BROKEN01/">
          <div class="tc-order">#BROKEN01</div>
          <div class="order-desc"><div>Заказ без цены</div></div>
          <div class="media-user-name">BuyerBroken</div>
        </a>
      </div>
    </body></html>
    """

    async def handler(request: httpx.Request) -> httpx.Response:
        return html_response(broken)

    async with make_client(handler) as client:
        with pytest.raises(FunPayParseError):
            await client.get_sales_orders()


@pytest.mark.asyncio
async def test_retry_after_429_retries_through_rate_limiter() -> None:
    requests: list[httpx.Request] = []
    limiter = RecordingLimiter()

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": "3"}, content=b"Too Many Requests")
        return html_response(fixture_html("home.html"))

    async with make_client(handler, limiter=limiter) as client:
        profile = await client.verify_and_get_profile()

    assert profile.user_id == "1234567"
    assert len(requests) == 2
    assert limiter.limit_calls == 2
    assert len(limiter.deferred) == 1
    assert limiter.deferred[0][1] == pytest.approx(3.0)


@pytest.mark.asyncio
async def test_block_redirect_raises_blocked_error_without_direct_follow() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(302, headers={"Location": "https://funpay.com/account/blocked"})

    async with make_client(handler) as client:
        with pytest.raises(FunPayBlockedError):
            await client.verify_and_get_profile()

    assert len(requests) == 1
