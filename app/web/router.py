import base64
import logging
import secrets

from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select

from app.core.config import get_settings
from app.core.paths import BUNDLE_DIR
from app.core.models import ChatMessage
from app.web.api import Account, DB
from app.core.security import SecurityError
from app.funpay.exceptions import FunPayAuthError, FunPayError, FunPayRateLimitError

ROOT = BUNDLE_DIR / "app" / "web"
templates = Jinja2Templates(directory=ROOT / "templates")
router = APIRouter()


@router.get("/", include_in_schema=False)
async def dashboard(request: Request):
    return templates.TemplateResponse(request=request, name="index.html",
                                      context={"configured": bool(get_settings().app_secret_key)})


@router.get("/ui/chats/{thread_id}/auto-ids", include_in_schema=False)
async def automatic_message_ids(thread_id: int, account: Account, db: DB) -> list[int]:
    """Метки исходящих сообщений, записанных AutoReplyService."""
    ids = await db.scalars(select(ChatMessage.id).where(
        ChatMessage.account_id == account.id,
        ChatMessage.thread_id == thread_id,
        ChatMessage.direction == "outgoing",
        ChatMessage.is_automatic.is_(True) | ChatMessage.fp_message_id.startswith(f"auto-{account.id}-"),
    ))
    return list(ids)


def error(status, message, headers=None):
    return JSONResponse({"detail": message}, status_code=status, headers=headers)


class AccessLogFilter(logging.Filter):
    """Uvicorn передаёт путь вместе со строкой запроса в третьем аргументе."""
    def filter(self, record):
        if isinstance(record.args, tuple) and len(record.args) == 5:
            client, method, path, version, status = record.args
            record.args = (client, method, str(path).partition("?")[0], version, status)
        return True


def install_web(app: FastAPI):
    logging.getLogger("uvicorn.access").addFilter(AccessLogFilter())
    app.include_router(router)
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.scope["path"] == "/health" and request.method == "GET":
            return await call_next(request)
        port = getattr(request.app.state, "desktop_port", None)
        if port is not None:
            # Only the launcher sets this after binding an IPv4 loopback socket.
            host = f"127.0.0.1:{port}"
            origin = request.headers.get("origin")
            if (not request.client or request.client.host != "127.0.0.1"
                    or request.headers.getlist("host") != [host]
                    or request.headers.get("sec-fetch-site") not in (None, "none", "same-origin")
                    or (origin is not None and origin != f"http://{host}")
                    or (request.method not in {"GET", "HEAD", "OPTIONS"} and not origin)):
                return error(403, "Доступ только из локальной панели")
        else:
            password = get_settings().dashboard_password
            if not password.strip():
                return error(503, "Настройте DASHBOARD_PASSWORD и перезапустите сервис")
            expected = base64.b64encode(("admin:" + password).encode())
            scheme, _, token = request.headers.get("authorization", "").partition(" ")
            if scheme.lower() != "basic" or not secrets.compare_digest(token.encode(), expected):
                return error(401, "Требуется вход", {"WWW-Authenticate": 'Basic realm="Pilot", charset="UTF-8"'})
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                origin = request.headers.get("origin")
                if ((origin and origin != str(request.base_url).rstrip("/"))
                        or request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}):
                    return error(403, "Отклонён запрос с другого сайта")
        try:
            response = await call_next(request)
        except Exception as exc:
            # Не передаём серверу traceback с телом запроса или параметрами прокси.
            logging.getLogger(__name__).error("Dashboard error: %s", type(exc).__name__)
            response = error(500, "Внутренняя ошибка сервиса")
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return error(422, "Проверьте формат и обязательные поля")

    @app.exception_handler(SecurityError)
    async def encryption(request, exc):
        return error(503, "Проверьте APP_SECRET_KEY в .env и перезапустите сервис")

    @app.exception_handler(FunPayError)
    async def upstream(request, exc):
        if isinstance(exc, FunPayRateLimitError):
            return error(429, "FunPay временно ограничил частоту запросов")
        if isinstance(exc, FunPayAuthError):
            return error(401, "FunPay не подтвердил сессию")
        return error(502, "Не удалось получить или обработать ответ FunPay")
