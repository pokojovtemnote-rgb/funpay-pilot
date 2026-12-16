from __future__ import annotations

import asyncio
import math
import random
import time
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field


@dataclass
class _LoopState:
    semaphore: asyncio.Semaphore
    key_locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    next_allowed: dict[str, float] = field(default_factory=dict)


class FunPayRateLimiter:
    """Единый асинхронный ограничитель запросов к FunPay.

    Все запросы проходят через ``async with limiter.limit(key)``. Ограничитель
    serializes запросы семафором (max_concurrent), удерживает отдельную очередь
    для каждого ключа (аккаунта) и добавляет случайную задержку в диапазоне
    [min_delay, max_delay] после каждого запроса. ``defer`` позволяет увеличить
    паузу для ключа, например по заголовку Retry-After.

    Состояние asyncio-примитивов создаётся лениво для каждого event loop, чтобы
    один экземпляр можно было безопасно использовать в разных циклах (в тестах).
    """

    def __init__(
        self,
        *,
        min_delay: float = 1.2,
        max_delay: float = 2.8,
        max_concurrent: int = 1,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        uniform: Callable[[float, float], float] = random.uniform,
    ) -> None:
        if min_delay < 0 or max_delay < 0:
            raise ValueError("min_delay and max_delay must be non-negative")
        if max_delay < min_delay:
            raise ValueError("max_delay must be greater than or equal to min_delay")
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be at least 1")

        self._min_delay = float(min_delay)
        self._max_delay = float(max_delay)
        self._max_concurrent = int(max_concurrent)
        self._clock = clock
        self._sleep = sleep
        self._uniform = uniform
        self._loop_states: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, _LoopState
        ] = weakref.WeakKeyDictionary()

    def _state(self) -> _LoopState:
        loop = asyncio.get_running_loop()
        state = self._loop_states.get(loop)
        if state is None:
            state = _LoopState(semaphore=asyncio.Semaphore(self._max_concurrent))
            self._loop_states[loop] = state
        return state

    def _lock_for(self, state: _LoopState, key: str) -> asyncio.Lock:
        lock = state.key_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            state.key_locks[key] = lock
        return lock

    def _jitter(self) -> float:
        if self._max_delay <= 0:
            return 0.0
        return self._uniform(self._min_delay, self._max_delay)

    @asynccontextmanager
    async def limit(self, key: str = "default") -> AsyncIterator[None]:
        key = str(key)
        state = self._state()
        lock = self._lock_for(state, key)

        async with lock:
            async with state.semaphore:
                while True:
                    now = self._clock()
                    wait_for = state.next_allowed.get(key, 0.0) - now
                    if wait_for <= 0:
                        break
                    await self._sleep(wait_for)
                try:
                    yield
                finally:
                    scheduled = self._clock() + self._jitter()
                    if scheduled > state.next_allowed.get(key, 0.0):
                        state.next_allowed[key] = scheduled

    async def defer(self, key: str, seconds: float) -> None:
        """Увеличить паузу перед следующим запросом ключа не менее чем на seconds."""
        key = str(key)
        delay = float(seconds)
        if not math.isfinite(delay) or delay < 0:
            raise ValueError("seconds must be a finite non-negative number")
        state = self._state()
        target = self._clock() + delay
        existing = state.next_allowed.get(key, 0.0)
        if target > existing:
            state.next_allowed[key] = target


_default_limiter: FunPayRateLimiter | None = None


def get_default_rate_limiter() -> FunPayRateLimiter:
    """Вернуть общий для процесса ограничитель запросов FunPay."""
    global _default_limiter
    if _default_limiter is None:
        _default_limiter = FunPayRateLimiter()
    return _default_limiter


def reset_default_rate_limiter() -> None:
    """Сбросить общий ограничитель (используется при перезапуске/в тестах)."""
    global _default_limiter
    _default_limiter = None
