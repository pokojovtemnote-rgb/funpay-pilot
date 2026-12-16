import logging
import secrets

import httpx
import pytest

from app.core.config import get_settings
from app.funpay.exceptions import (
    FunPayAuthError, FunPayBlockedError, FunPayParseError, FunPayRateLimitError,
    FunPayRequestError,
)
from app.funpay.parsers import (
    parse_chat_history, parse_chat_threads, parse_lots, parse_orders, parse_seller_lots,
)
from app.main import app
from app.web.router import AccessLogFilter
from tests.test_funpay_client import RecordingLimiter, fixture_html, html_response, make_client


@pytest.mark.asyncio
async def test_panel_requires_password(panel_auth, monkeypatch):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        for path in ("/", "/docs", "/openapi.json", "/static/pilot.js", "/api/account"):
            response = await c.get(path)
            assert response.status_code == 401
            assert response.headers["www-authenticate"].startswith("Basic")
        assert (await c.post("/api/scheduler/pause")).status_code == 401
        assert (await c.get("/", auth=("admin", secrets.token_urlsafe()))).status_code == 401
        assert (await c.get("/", auth=panel_auth)).status_code == 200
        assert (await c.get("/api/scheduler/status", auth=panel_auth)).status_code == 200
        assert (await c.get("/health")).status_code == 200
        monkeypatch.setattr(get_settings(), "dashboard_password", "  ")
        assert (await c.get("/")).status_code == 503
        assert (await c.get("/api/account")).status_code == 503
        assert (await c.get("/health")).status_code == 200


def test_no_query_in_access_log():
    marker = secrets.token_urlsafe()
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 1, "%s %s %s %s %s",
                               ("local", "GET", "/api/account?golden_key="+marker, "1.1", 200), None)
    assert AccessLogFilter().filter(record)
    assert marker not in record.getMessage()


@pytest.mark.parametrize("parser,container", [
    (parse_lots, "offer-list"), (parse_seller_lots, "offer-list"),
    (parse_orders, "orders-list"), (parse_chat_threads, "chat-list"),
])
def test_empty_or_unrecognized(parser, container):
    assert parser(f'<div class="{container}"></div>') == []
    with pytest.raises(FunPayParseError):
        parser(f'<div class="{container}"><div class="new-row">changed</div></div>')


def test_chat_direction():
    assert not parse_chat_history('<div class="chat-messages"></div>', "5").messages
    with pytest.raises(FunPayParseError):
        parse_chat_history('<div class="chat-message" data-id="2"><div class="chat-msg-text">x</div></div>', "5")


@pytest.mark.asyncio
@pytest.mark.parametrize("body,error", [("Forbidden", FunPayAuthError), ("captcha", FunPayBlockedError)])
async def test_denied_no_retry(body, error):
    limiter = RecordingLimiter()
    async with make_client(lambda req: httpx.Response(403, text=body), limiter=limiter) as client:
        with pytest.raises(error):
            await client.verify_and_get_profile()
    assert limiter.limit_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("method,count", [("GET", 3), ("POST", 1)])
async def test_rate_limit_final_pause(method, count):
    limiter = RecordingLimiter()
    async with make_client(lambda req: httpx.Response(429, headers={"Retry-After":"7"}),
                           limiter=limiter) as client:
        with pytest.raises(FunPayRateLimitError):
            await client._request(method, "/")
    assert limiter.limit_calls == len(limiter.deferred) == count
    assert limiter.deferred[-1][1] == 7


@pytest.mark.asyncio
@pytest.mark.parametrize("before,after", [
    *[(f'name="{n}"', 'name="missing"') for n in
      ("csrf_token","node_id","form_created_at","offer_id","price","amount","offer_desc")],
    ("61000001", "61000002"), ("/lots/offerSave","/chat/sendMessage"),
    ("</form>", '<input name="price" value="2"></form>'),
    ('name="deleted"', 'name="deleted" checked'),
])
async def test_unsafe_form_never_written(before, after):
    changed = fixture_html("offer_edit.html").replace(before, after)
    methods = []

    def handler(req):
        methods.append(req.method)
        return html_response(changed)

    async with make_client(handler) as client:
        with pytest.raises(FunPayParseError):
            await client.update_lot_price(61000001, 80)
    assert methods == ["GET"]


@pytest.mark.asyncio
async def test_no_echo_or_redirect(caplog):
    def echo(req):
        return httpx.Response(200, text=req.headers["cookie"])

    async with make_client(echo) as client:
        with pytest.raises(FunPayRequestError) as err:
            await client.verify_and_get_profile()
        secret = client._client.cookies.get("golden_key")
        assert secret not in str(err.value) + repr(client) + caplog.text

    for location in ("http://funpay.com/", "https://other.funpay.com/", "/chat/"):
        limiter = RecordingLimiter()
        async with make_client(lambda req: httpx.Response(307, headers={"Location":location}),
                               limiter=limiter) as client:
            with pytest.raises(FunPayRequestError):
                await client._request("POST" if location == "/chat/" else "GET", "/")
        assert limiter.limit_calls == 1
