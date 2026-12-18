from __future__ import annotations

import asyncio

from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.schedulers.base import SchedulerNotRunningError
from sqlalchemy import select, update

from app.analytics.service import AnalyticsService
from app.core.config import get_settings
from app.core.database import get_session_factory
from app.core.models import ActivityLog, FpAccount
from app.funpay.ai_responder import AiResponder
from app.funpay.bumper import Bumper
from app.funpay.chat import AutoReplyService, ChatService
from app.funpay.delivery import DeliveryService
from app.funpay.client_factory import build_client_for_account
from app.funpay.exceptions import FunPayAuthError
from app.funpay.repricer import RepricerService


class SchedulerService:
    """Фоновый планировщик и внутренняя система событий (ActivityLog)."""

    def __init__(
        self,
        session_factory=None,
        *,
        settings=None,
        repricer: RepricerService | None = None,
        analytics: AnalyticsService | None = None,
        auto_reply: AutoReplyService | None = None,
        chat_service: ChatService | None = None,
        client_factory: Callable[[FpAccount], Any] | None = None,
        scheduler: AsyncIOScheduler | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._repricer = repricer
        self._analytics = analytics
        self._auto_reply = auto_reply
        self._chat_service = chat_service
        self._client_factory = client_factory or build_client_for_account
        self._scheduler = scheduler
        self._paused = False
        self.price_lock = asyncio.Lock()
        self.sync_lock = asyncio.Lock()
        self._bumper = None
        self._dry_run = None
        self._started = False
        self._intervals: dict[str, int] = {}

    def _get_settings(self):
        return self._settings if self._settings is not None else get_settings()

    def _get_session_factory(self):
        if self._session_factory is None:
            self._session_factory = get_session_factory()
        return self._session_factory

    def _ensure_services(self) -> None:
        session_factory = self._get_session_factory()
        if self._chat_service is None:
            self._chat_service = ChatService(
                session_factory, client_provider=self._client_factory
            )
        if self._repricer is None:
            self._repricer = RepricerService(
                session_factory, client_provider=self._client_factory
            )
        if self._analytics is None:
            self._analytics = AnalyticsService(
                session_factory, client_provider=self._client_factory
            )
        if self._auto_reply is None:
            self._auto_reply = AutoReplyService(
                session_factory,
                client_provider=self._client_factory,
                chat_service=self._chat_service,
            )

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def repricer(self) -> RepricerService:
        self._ensure_services()
        assert self._repricer is not None
        return self._repricer

    @repricer.setter
    def repricer(self, value: RepricerService) -> None:
        self._repricer = value

    @property
    def analytics(self) -> AnalyticsService:
        self._ensure_services()
        assert self._analytics is not None
        return self._analytics

    @analytics.setter
    def analytics(self, value: AnalyticsService) -> None:
        self._analytics = value

    @property
    def auto_reply(self) -> AutoReplyService:
        self._ensure_services()
        assert self._auto_reply is not None
        return self._auto_reply

    @auto_reply.setter
    def auto_reply(self, value: AutoReplyService) -> None:
        self._auto_reply = value

    @property
    def chat_service(self) -> ChatService:
        self._ensure_services()
        assert self._chat_service is not None
        return self._chat_service

    @property
    def bumper(self) -> Bumper:
        if self._bumper is None:
            self._bumper = Bumper(self._get_session_factory())
        return self._bumper

    def start(self) -> None:
        if self._scheduler is None:
            self._scheduler = AsyncIOScheduler(timezone="UTC")
        if self._scheduler.running:
            self._started = True
            return
        settings = self._get_settings()
        base = int(settings.default_check_interval_sec)
        repricer_interval = int(settings.repricer_interval_sec or base)
        analytics_interval = int(settings.analytics_sync_interval_sec or base)
        chat_interval = int(settings.chat_poll_interval_sec or base)
        self._intervals = {
            "repricer": repricer_interval,
            "analytics": analytics_interval,
            "chat": chat_interval,
            "bumper": base,
        }
        self._scheduler.add_job(
            self.run_repricer_cycle,
            trigger="interval",
            seconds=repricer_interval,
            id="repricer",
            name="Repricer cycle",
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
        self._scheduler.add_job(
            self.run_analytics_cycle,
            trigger="interval",
            seconds=analytics_interval,
            id="analytics",
            name="Analytics sync",
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
        self._scheduler.add_job(
            self.run_chat_cycle,
            trigger="interval",
            seconds=chat_interval,
            id="chat",
            name="Chat auto-reply",
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
        self._scheduler.add_job(
            self.run_bump_cycle, trigger="interval", seconds=base, id="bumper",
            name="Auto bump", max_instances=1, coalesce=True, replace_existing=True,
        )
        from app.core.backup import backup
        self._scheduler.add_job(backup, "interval", days=1, id="backup", max_instances=1)
        self._scheduler.add_job(self.run_online, "interval", seconds=240, jitter=120,
                                id="online", max_instances=1)
        self._scheduler.start(paused=self._paused)
        self._started = True

    def pause(self) -> None:
        self._paused = True
        if self._scheduler is not None and self._scheduler.running:
            try:
                self._scheduler.pause()
            except SchedulerNotRunningError:
                pass

    def resume(self) -> None:
        self._paused = False
        if self._scheduler is not None and self._scheduler.running:
            try:
                self._scheduler.resume()
            except SchedulerNotRunningError:
                pass

    def shutdown(self) -> None:
        if self._scheduler is not None and self._scheduler.running:
            try:
                self._scheduler.shutdown(wait=False)
            except SchedulerNotRunningError:
                pass
        self._started = False

    @property
    def dry_run(self):
        if self._dry_run is None:
            return bool(self._get_settings().repricer_dry_run)
        return self._dry_run

    async def set_dry_run(self, enabled: bool):
        async with self.price_lock:
            self._dry_run = enabled

    def status(self) -> dict[str, Any]:
        jobs: list[dict[str, Any]] = []
        running = False
        if self._scheduler is not None:
            running = bool(self._scheduler.running)
            try:
                scheduled_jobs = self._scheduler.get_jobs()
            except SchedulerNotRunningError:
                scheduled_jobs = []
            for job in scheduled_jobs:
                next_run = job.next_run_time
                jobs.append(
                    {
                        "id": job.id,
                        "name": job.name,
                        "interval_sec": self._intervals.get(job.id),
                        "next_run_time": (
                            next_run.astimezone(timezone.utc).isoformat()
                            if isinstance(next_run, datetime)
                            else None
                        ),
                    }
                )
        return {
            "paused": self._paused,
            "is_paused": self._paused,
            "running": running,
            "dry_run": self.dry_run,
            "jobs": jobs,
            "intervals": dict(self._intervals),
        }

    async def _load_active_accounts(self) -> list[FpAccount]:
        async with self._get_session_factory()() as session:
            accounts = (
                await session.execute(
                    select(FpAccount)
                    .where(FpAccount.is_active.is_(True))
                    .order_by(FpAccount.id)
                )
            ).scalars().all()
            return list(accounts)

    async def record_account_error(self, task_name: str, account: FpAccount, exc: Exception) -> None:
        await self._write_error_log(task_name, account.id, exc, expected_session=account.golden_key_enc)

    async def _write_error_log(
        self,
        task_name: str,
        account_id: int | None,
        exc: BaseException,
        *,
        expected_session: str | None = None,
    ) -> None:
        is_auth = isinstance(exc, FunPayAuthError)
        event_type = "funpay_auth_error" if is_auth else f"{task_name}_error"
        reason = exc.__class__.__name__
        try:
            async with self._get_session_factory()() as session:
                if is_auth and account_id is not None:
                    # A reconnect rotates the ciphertext. An old request must
                    # never deactivate a freshly verified replacement session.
                    statement = update(FpAccount).where(FpAccount.id == account_id)
                    if expected_session is not None:
                        statement = statement.where(FpAccount.golden_key_enc == expected_session)
                    changed = await session.execute(statement.values(
                        is_active=False, last_checked_at=datetime.now(timezone.utc)
                    ))
                    if not changed.rowcount:
                        return
                session.add(
                    ActivityLog(
                        account_id=account_id,
                        level="ERROR",
                        event_type=event_type,
                        message=(
                            f"Ошибка операции «{task_name}» · "
                            f"{exc.__class__.__name__}"
                        ),
                        reason=reason,
                        details={
                            "task": task_name,
                            "error_type": exc.__class__.__name__,
                            "auth_error": is_auth,
                        },
                        is_read=False,
                    )
                )
                await session.commit()
        except Exception:  # noqa: BLE001 - логирование ошибки не должно ронять планировщик
            return

    async def _run_guarded(
        self,
        task_name: str,
        func: Callable[[], Awaitable[None]],
    ) -> None:
        try:
            await func()
        except FunPayAuthError as exc:
            await self._write_error_log(task_name, None, exc)
        except Exception as exc:  # noqa: BLE001
            await self._write_error_log(task_name, None, exc)

    async def _run_per_account(
        self,
        task_name: str,
        runner: Callable[[FpAccount, Any], Awaitable[None]],
    ) -> None:
        try:
            accounts = await self._load_active_accounts()
        except Exception as exc:  # noqa: BLE001
            await self._write_error_log(task_name, None, exc)
            return

        for account in accounts:
            client = None
            try:
                client = self._client_factory(account)
                await runner(account, client)
            except Exception as exc:  # noqa: BLE001
                await self.record_account_error(task_name, account, exc)
            finally:
                if client is not None:
                    try:
                        await client.aclose()
                    except Exception:  # noqa: BLE001
                        pass

    async def run_repricer_cycle(self, *, dry_run: bool | None = None) -> None:
        if self._paused:
            return

        async def inner() -> None:
            async def runner(account: FpAccount, client: Any) -> None:
                await self.repricer.run_account_cycle(
                    account.id, dry_run=self.dry_run if dry_run is None else dry_run, client=client
                )

            await self._run_per_account("repricer", runner)

        if not self.price_lock.locked():
            async with self.price_lock:
                await self._run_guarded("repricer", inner)

    async def run_bump_cycle(self) -> None:
        if self._paused:
            return

        async def runner(account, client):
            await self.bumper.run(account.id, client, automatic=True)

        await self._run_per_account("bumper", runner)

    async def run_online(self):
        async def ping(account, client):
            if account.always_online_enabled:
                await client.ping()

        if not self._paused:
            await self._run_per_account("online", ping)

    async def run_analytics_cycle(self) -> None:
        if self._paused:
            return

        async def inner() -> None:
            async def runner(account: FpAccount, client: Any) -> None:
                async with self.sync_lock:
                    orders = await self.analytics.sync_orders(account.id, client=client)
                    async with self.price_lock:
                        service = DeliveryService(self._get_session_factory(), dry_run=self.dry_run)
                        await service.process_orders(
                            account.id, client=client, order_ids=[order.id for order in orders]
                        )

            await self._run_per_account("analytics", runner)

        await self._run_guarded("analytics", inner)

    async def run_chat_cycle(self) -> None:
        if self._paused:
            return

        async def inner() -> None:
            async def runner(account: FpAccount, client: Any) -> None:
                async def refresh():
                    async with self.sync_lock:
                        await self.chat_service.sync_account(account.id, client=client)

                await refresh()
                # Only one responder owns the batch. Manual sync may import more
                # messages during generation, which must wait for the next cycle.
                ai = AiResponder(self._get_session_factory())
                if not await ai.process_pending(account.id, client=client, refresh=refresh):
                    await self.auto_reply.process_pending(account.id, client=client)

            await self._run_per_account("chat", runner)

        await self._run_guarded("chat", inner)
