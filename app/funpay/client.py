from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from types import TracebackType
from urllib.parse import urlencode, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup
from pydantic import SecretStr

from app.funpay.exceptions import (
    FunPayAuthError,
    FunPayBlockedError,
    FunPayParseError,
    FunPayRateLimitError,
    FunPayRequestError,
    FunPayUpdateError,
)
from app.funpay.parsers import (
    FunPayChatHistory,
    FunPayChatMessage,
    FunPayChatThread,
    FunPayLot,
    FunPayOrder,
    FunPayProfile,
    OfferEditForm,
    parse_chat_history,
    parse_chat_threads,
    parse_lots,
    parse_offer_edit_form,
    parse_orders,
    parse_profile,
    parse_seller_lots,
    SellerLot,
)
from app.funpay.rate_limiter import FunPayRateLimiter, get_default_rate_limiter

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


class FunPayClient:
    """Единый асинхронный HTTP-клиент FunPay для одного аккаунта.

    Все запросы, включая повторы и ручные редиректы, проходят через общий
    асинхронный rate-limiter. golden_key передаётся только как cookie и никогда
    не попадает в сообщения ошибок, repr или журналы.
    """

    def __init__(
        self,
        golden_key: str,
        user_agent: str,
        *,
        proxy_url: str | None = None,
        rate_limiter: FunPayRateLimiter | None = None,
        account_key: str | None = None,
        timeout: float = 15.0,
        max_retries: int = 2,
        max_redirects: int = 3,
        base_url: str = "https://funpay.com",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not isinstance(golden_key, str) or not golden_key.strip():
            raise ValueError("golden_key must be a non-empty string")
        if not isinstance(user_agent, str) or not user_agent.strip():
            raise ValueError("user_agent must be a non-empty string")
        if max_retries < 0:
            raise ValueError("max_retries must be non-negative")
        if max_redirects < 0:
            raise ValueError("max_redirects must be non-negative")
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a positive number")

        normalized_base = base_url.rstrip("/")
        if normalized_base != "https://funpay.com":
            raise ValueError("Expected the FunPay HTTPS origin")
        self._credentials = tuple(SecretStr(v) for v in (golden_key, proxy_url) if v)

        self._base_url = normalized_base

        self._rate_limiter = rate_limiter or get_default_rate_limiter()
        # Не используем сам golden_key как ключ очереди, чтобы секрет не оказался в логах.
        self._account_key = str(account_key) if account_key else "default"
        self._max_retries = int(max_retries)
        self._max_redirects = int(max_redirects)
        self.probe_mode = False
        self.probe_html = None
        self.csrf_token: str | None = None
        self.user_id: str | None = None

        default_headers = {
            "User-Agent": user_agent,
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.5",
        }
        client_kwargs: dict[str, object] = {
            "headers": default_headers,
            "cookies": {"golden_key": golden_key},
            "timeout": httpx.Timeout(float(timeout)),
            "follow_redirects": False,
            "trust_env": False,
        }
        if proxy_url:
            client_kwargs["proxy"] = proxy_url
        if transport is not None:
            client_kwargs["transport"] = transport
        try:
            self._client = httpx.AsyncClient(**client_kwargs)  # type: ignore[arg-type]
        except (ValueError, TypeError, httpx.InvalidURL, ImportError, OverflowError):
            raise ValueError("Invalid FunPay HTTP client configuration") from None

    def __repr__(self) -> str:
        return (
            f"FunPayClient(base_url={self._base_url!r}, "
            f"closed={self._client.is_closed})"
        )

    async def __aenter__(self) -> FunPayClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    def _build_url(self, path_or_url: str) -> str:
        if path_or_url.startswith(("http://", "https://")):
            url = path_or_url
        else:
            url = f"{self._base_url}/{path_or_url.lstrip('/')}"
        self._ensure_allowed_url(url)
        return url

    def _ensure_allowed_url(self, url: str) -> None:
        try:
            target = httpx.URL(url)
        except (ValueError, httpx.InvalidURL):
            raise FunPayRequestError("Malformed FunPay URL") from None
        if (target.scheme != "https" or target.host != "funpay.com"
                or target.port not in (None, 443) or target.userinfo):
            raise FunPayRequestError("Refusing a different origin")
        self._reject_reflection(url)

    def _reject_reflection(self, text: str) -> None:
        if any(item.get_secret_value() in text for item in self._credentials):
            raise FunPayRequestError("Unexpected credential in upstream data")

    @staticmethod
    def _path_lower(url: str | httpx.URL) -> str:
        return urlsplit(str(url)).path.lower()

    @classmethod
    def _is_login_url(cls, url: str | httpx.URL) -> bool:
        path = cls._path_lower(url)
        return "account/login" in path or path.rstrip("/").endswith("/login")

    @classmethod
    def _is_blocked_url(cls, url: str | httpx.URL) -> bool:
        path = cls._path_lower(url)
        return "account/blocked" in path or "blocked" in path

    @staticmethod
    def _retry_backoff(retry_number: int) -> float:
        return min(60.0, 2.0 ** max(1, retry_number))

    @staticmethod
    def _retry_after_seconds(response: httpx.Response) -> float | None:
        raw = response.headers.get("retry-after")
        if not raw:
            return None
        value = raw.strip()
        try:
            seconds = float(value)
        except ValueError:
            try:
                moment = parsedate_to_datetime(value)
            except (TypeError, ValueError, IndexError, OverflowError):
                return None
            if moment is None:
                return None
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            return max(0.0, (moment - datetime.now(timezone.utc)).total_seconds())
        if not math.isfinite(seconds) or seconds < 0:
            return None
        return seconds

    async def _request(
        self,
        method: str,
        path_or_url: str,
        *,
        params: dict[str, str] | None = None,
        data: list[tuple[str, str]] | dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        current_method = method.upper()
        if self.probe_mode and current_method != "GET":
            raise FunPayRequestError("Read-only diagnostic")
        target = self._build_url(path_or_url)
        current_params = params
        current_data = data
        current_headers = headers
        retries = 0
        redirects = 0

        while True:
            can_retry = current_method in _SAFE_METHODS
            network_error: httpx.HTTPError | None = None
            response: httpx.Response | None = None

            request_content: bytes | None = None
            request_headers = dict(current_headers) if current_headers else {}
            if current_data is not None:
                pairs = (
                    list(current_data.items())
                    if isinstance(current_data, dict)
                    else list(current_data)
                )
                request_content = urlencode(pairs).encode("utf-8")
                request_headers.setdefault(
                    "Content-Type", "application/x-www-form-urlencoded"
                )

            async with self._rate_limiter.limit(self._account_key):
                try:
                    response = await self._client.request(
                        current_method,
                        target,
                        params=current_params,
                        content=request_content,
                        headers=request_headers or None,
                    )
                except httpx.HTTPError as exc:
                    network_error = exc
                except (httpx.InvalidURL, ValueError, OSError, OverflowError):
                    raise FunPayRequestError("Invalid FunPay transport configuration") from None
                if response is not None and response.status_code == 429:
                    delay = self._retry_after_seconds(response)
                    if delay is None:
                        delay = self._retry_backoff(retries + 1)
                    # Установить паузу до освобождения очереди, в том числе для POST.
                    await self._rate_limiter.defer(self._account_key, delay)

            if network_error is not None:
                if can_retry and retries < self._max_retries:
                    retries += 1
                    await self._rate_limiter.defer(
                        self._account_key, self._retry_backoff(retries)
                    )
                    continue
                if isinstance(network_error, httpx.TimeoutException):
                    raise FunPayRequestError("FunPay request timed out") from None
                raise FunPayRequestError("FunPay request failed") from None

            if response is None:
                raise FunPayRequestError("FunPay returned no response")

            status = response.status_code
            if status in _REDIRECT_STATUSES:
                location = response.headers.get("location")
                if not location:
                    raise FunPayRequestError("FunPay returned a redirect without Location")
                try:
                    resolved = urljoin(str(response.url), location)
                except ValueError:
                    raise FunPayRequestError("FunPay returned an invalid redirect URL") from None
                self._ensure_allowed_url(resolved)
                if self._is_blocked_url(resolved):
                    raise FunPayBlockedError("FunPay blocked or restricted this account")
                if self._is_login_url(resolved):
                    raise FunPayAuthError("FunPay session is not authenticated")
                if not can_retry:
                    raise FunPayRequestError("Unexpected redirect after write")
                redirects += 1
                if redirects > self._max_redirects:
                    raise FunPayRequestError("Too many redirects from FunPay")
                if status == 303:
                    current_method = "GET"
                    current_data = None
                target = resolved
                current_params = None
                continue

            if status == 401:
                raise FunPayAuthError("FunPay session is not authenticated")
            if status == 403:
                try:
                    body_hint = response.text[:4000].lower()
                except Exception:
                    body_hint = ""
                block_markers = ("blocked", "заблок", "проверк", "captcha", "cloudflare")
                if self._is_blocked_url(response.url) or any(
                    marker in body_hint for marker in block_markers
                ):
                    raise FunPayBlockedError("FunPay blocked or restricted this account")
                raise FunPayAuthError("FunPay denied access to this resource")
            if status == 429:
                if can_retry and retries < self._max_retries and delay <= 60:
                    retries += 1
                    continue
                raise FunPayRateLimitError("FunPay rate limit exceeded")
            if status >= 500:
                if can_retry and retries < self._max_retries:
                    retries += 1
                    await self._rate_limiter.defer(
                        self._account_key, self._retry_backoff(retries)
                    )
                    continue
                raise FunPayRequestError(f"FunPay server error (HTTP {status})")
            if status >= 300:
                raise FunPayRequestError(f"FunPay request failed (HTTP {status})")

            if self._is_blocked_url(response.url):
                raise FunPayBlockedError("FunPay blocked or restricted this account")
            if self._is_login_url(response.url):
                raise FunPayAuthError("FunPay session is not authenticated")
            self._reject_reflection(response.text)
            if self.probe_mode:
                self.probe_html = response.text
            return response

    async def verify_and_get_profile(self) -> FunPayProfile:
        response = await self._request("GET", "/")
        profile = parse_profile(response.text)
        if self.user_id and str(profile.user_id) != str(self.user_id):
            raise FunPayAuthError("Unexpected account")
        self.csrf_token = profile.csrf_token
        self.user_id = profile.user_id
        return profile

    async def get_seller_lots(self, *, profile=None) -> list[SellerLot]:
        profile = profile or await self.verify_and_get_profile()
        if not str(profile.user_id).isdigit():
            raise FunPayParseError("Invalid profile ID")
        response = await self._request("GET", f"/users/{profile.user_id}/")
        return parse_seller_lots(response.text)

    async def get_subcategory_lots(self, subcategory_id: int) -> list[FunPayLot]:
        try:
            subcategory_int = int(subcategory_id)
        except (TypeError, ValueError):
            raise ValueError("subcategory_id must be a positive integer") from None
        if subcategory_int <= 0:
            raise ValueError("subcategory_id must be a positive integer")
        response = await self._request("GET", f"/lots/{subcategory_int}/")
        return parse_lots(response.text)

    @staticmethod
    def _format_price(new_price: float | Decimal) -> str:
        try:
            price = Decimal(str(new_price))
        except (InvalidOperation, ValueError, TypeError):
            raise ValueError("new_price must be a positive finite number") from None
        if not price.is_finite() or price <= 0:
            raise ValueError("new_price must be a positive finite number")
        text = format(price.normalize(), "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        if not text:
            raise ValueError("new_price must be a positive finite number")
        return text

    async def update_lot_price(self, lot_id: int, new_price: float) -> None:
        await self._edit(lot_id, new_price)

    async def deactivate_lot(self, lot_id):
        await self._edit(lot_id, deactivate=True)

    async def offer_price(self, lot_id):
        return await self._edit(lot_id)

    async def ping(self):
        await self._request("GET", "/")

    async def _edit(self, lot_id, new_price=None, *, deactivate=False):
        try:
            lot_id_int = int(lot_id)
        except (TypeError, ValueError):
            raise ValueError("lot_id must be a positive integer") from None
        if lot_id_int <= 0:
            raise ValueError("lot_id must be a positive integer")
        price_text = self._format_price(new_price) if new_price is not None else None

        edit_response = await self._request(
            "GET", "/lots/offerEdit", params={"offer": str(lot_id_int)}
        )
        form: OfferEditForm = parse_offer_edit_form(edit_response.text, check_hidden=self.probe_mode)

        values = dict(form.fields)
        if values["offer_id"] != str(lot_id_int):
            raise FunPayParseError("Unexpected offer ID")
        price_field = "price" if "price" in values else "fields[price]"

        updated_fields = [
            (name, price_text if name == price_field else value)
            for name, value in form.fields
        ]

        if deactivate:
            if not any(k in ("active", "fields[active]") for k, _ in form.fields):
                raise FunPayParseError("Active checkbox missing")
            updated_fields = [(k, v) for k, v in form.fields
                              if k not in ("active", "fields[active]") or v == "0"]
        elif price_text is None:
            return Decimal(values[price_field].replace(",", "."))
        save_url = form.action
        try:
            save_response = await self._request(
                "POST",
                save_url,
                data=updated_fields,
                headers={"Referer": str(edit_response.url)},
            )
        except FunPayRequestError:
            raise FunPayUpdateError("Failed to save the lot price") from None

        try:
            payload = save_response.json()
        except ValueError:
            raise FunPayUpdateError("FunPay returned a non-JSON response while saving") from None
        if not isinstance(payload, dict):
            raise FunPayUpdateError("FunPay returned an unexpected save response")
        has_error = bool(payload.get("error")) or bool(payload.get("errors"))
        if payload.get("success") is not True or has_error:
            raise FunPayUpdateError("FunPay rejected the lot price update")

    async def get_game_id(self, node_id: str) -> str:
        node = int(node_id)
        response = await self._request("GET", f"/lots/{node}/trade")
        soup = BeautifulSoup(response.text, "html.parser")
        candidates = set()
        for el in soup.select("[data-game-id], [name=game_id]"):
            if el.get("data-node-id") not in (None, str(node)):
                continue
            value = el.get("data-game-id") or el.get("value")
            if value and value.isdigit():
                candidates.add(value)
        if len(candidates) != 1:
            raise FunPayParseError("No unique game ID")
        return candidates.pop()

    async def raise_lots(self, node_id: str, game_id: str) -> int:
        """Return remaining cooldown in seconds or zero on confirmed success."""
        node, game = int(node_id), int(game_id)
        if min(node, game) < 1:
            raise ValueError("Invalid category")
        if not self.csrf_token:
            await self.verify_and_get_profile()
        response = await self._request(
            "POST", "/lots/raise",
            data={"game_id": str(game), "node_id": str(node), "node_ids[]": str(node),
                  "csrf_token": self.csrf_token},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        try:
            payload = response.json()
        except ValueError:
            raise FunPayParseError("Malformed bump result") from None
        if not isinstance(payload, dict) or payload.get("url"):
            raise FunPayUpdateError("Unexpected bump response")
        text = str(payload.get("msg") or payload.get("message") or payload.get("error") or "")
        if re.search(r"подождите|через|wait|повторите", text, re.I):
            matches = re.findall(r"(\d+)\s*(час|ч|мин|сек|hour|min|sec)", text.lower())
            delay = sum(int(n) * (3600 if u.startswith(("ч", "h")) else
                                 60 if u.startswith(("м", "m")) else 1) for n, u in matches)
            if 0 < delay <= 604800:
                return delay
            raise FunPayParseError("Unknown bump cooldown")
        status = str(payload.get("status") or "").lower()
        if (payload.get("error") or payload.get("errors") or payload.get("success") is False
                or status in {"error", "failed", "fail"}
                or not (payload.get("success") is True or payload.get("error") is False
                        or status in {"ok", "success"})):
            raise FunPayUpdateError("FunPay did not confirm bump")
        return 0

    async def get_sales_orders(self, limit: int = 1000000, *, pages=None) -> list[FunPayOrder]:
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValueError("limit must be a non-negative integer")
        if limit < 0:
            raise ValueError("limit must be a non-negative integer")
        from app.core.config import get_settings

        orders, seen = {}, set()
        cursor = None
        resume = getattr(self, "sales_cursor", None)
        self.sales_cursor = None
        for index in range(pages or get_settings().order_pages_per_cycle):
            response = await self._request("GET", "/orders/trade",
                                           params={"continue": cursor} if cursor else None)
            for order in parse_orders(response.text, limit=limit):
                orders.setdefault(order.order_id, order)
                if len(orders) >= limit:
                    return list(orders.values())
            soup = BeautifulSoup(response.text, "html.parser")
            field = soup.select_one('[name="continue"], [data-continue]')
            cursor = (field.get("value") or field.get("data-continue")) if field else None
            if not cursor or cursor in seen:
                break
            if index == 0 and resume:
                cursor = resume
            seen.add(cursor)
        else:
            self.sales_cursor = cursor
        return list(orders.values())

    def _update_csrf_from_html(self, html: str) -> None:
        """Мягко обновить csrf-токен из data-app-data, если он есть на странице."""
        try:
            soup = BeautifulSoup(html, "html.parser")
            body = soup.find("body")
            raw = body.get("data-app-data") if body is not None else None
            if not isinstance(raw, str) or not raw.strip():
                return
            data = json.loads(raw)
            if not isinstance(data, dict):
                return
            token = data.get("csrf-token") or data.get("csrf_token")
            if isinstance(token, str) and token.strip():
                self.csrf_token = token.strip()
        except Exception:
            return

    async def get_chat_threads(self) -> list[FunPayChatThread]:
        response = await self._request("GET", "/chat/")
        self._update_csrf_from_html(response.text)
        return parse_chat_threads(response.text)

    async def get_chat_history(self, chat_id: str | int) -> FunPayChatHistory:
        chat_key = str(chat_id).strip()
        if not chat_key:
            raise ValueError("chat_id must be a non-empty string")
        response = await self._request("GET", "/chat/", params={"node": chat_key})
        self._update_csrf_from_html(response.text)
        return parse_chat_history(response.text, chat_key, own_user_id=self.user_id)

    async def get_chat_messages(self, chat_id: str | int) -> list[FunPayChatMessage]:
        history = await self.get_chat_history(chat_id)
        return history.messages

    async def send_chat_message(
        self,
        chat_id: str | int,
        text: str,
        *,
        node: str | int | None = None,
    ) -> dict:
        chat_key = str(chat_id).strip()
        if not chat_key:
            raise ValueError("chat_id must be a non-empty string")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("message text must be a non-empty string")
        node_key = str(node).strip() if node is not None and str(node).strip() else chat_key
        if not self.csrf_token:
            await self.verify_and_get_profile()
        if not self.csrf_token:
            raise FunPayAuthError("Missing chat CSRF token")
        fields = [
            ("chat_id", chat_key),
            ("node", node_key),
            ("message", text),
            ("csrf_token", self.csrf_token or ""),
        ]
        response = await self._request(
            "POST",
            "/chat/sendMessage",
            data=fields,
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Referer": f"{self._base_url}/chat/?node={chat_key}",
            },
        )
        try:
            payload = response.json()
        except ValueError:
            raise FunPayRequestError(
                "FunPay returned a non-JSON response while sending a chat message"
            ) from None
        if not isinstance(payload, dict):
            raise FunPayRequestError("FunPay returned an unexpected chat response")
        error = payload.get("error") or payload.get("errors")
        status = str(payload.get("status") or "").strip().lower()
        confirmed = payload.get("success") is True or status in {"ok", "success"}
        if not confirmed or error or payload.get("success") is False or status in {"error", "fail", "failed"}:
            raise FunPayRequestError("FunPay rejected the chat message")
        return payload
