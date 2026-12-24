from __future__ import annotations

import time
from collections import deque
from typing import Callable


class SlidingWindowRateLimiter:
    """按滑动时间窗口限制真实网络调用的速率。

    与本项目只限制“最小间隔”的朴素节流不同，这里同时限制窗口内的调用次数，
    避免长时间运行的逐股抓取任务在短时间内集中触发数据源限流。
    计时与等待函数可注入，便于离线单元测试。
    """

    def __init__(
        self,
        max_calls: int,
        window_seconds: float = 60.0,
        *,
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], None] | None = None,
    ):
        if max_calls < 1:
            raise ValueError("max_calls 必须大于等于 1")
        if window_seconds <= 0:
            raise ValueError("window_seconds 必须大于 0")
        self.max_calls = int(max_calls)
        self.window_seconds = float(window_seconds)
        self._clock = clock or time.monotonic
        self._sleep = sleeper or (lambda seconds: time.sleep(seconds))
        self._calls: deque[float] = deque()
        self.total_waits = 0
        self.total_wait_seconds = 0.0

    def _prune(self, now: float) -> None:
        boundary = now - self.window_seconds
        while self._calls and self._calls[0] <= boundary:
            self._calls.popleft()

    def acquire(self) -> float:
        """获取一个调用名额；必要时等待，返回累计等待秒数。"""
        waited = 0.0
        while True:
            now = self._clock()
            self._prune(now)
            if len(self._calls) < self.max_calls:
                break
            delay = self._calls[0] + self.window_seconds - now
            if delay <= 0:
                break
            delay = max(delay, 0.01)
            self.total_waits += 1
            self.total_wait_seconds += delay
            waited += delay
            self._sleep(delay)
        self._calls.append(self._clock())
        return waited

    @property
    def stats(self) -> dict[str, float | int]:
        return {
            "max_calls": self.max_calls,
            "window_seconds": self.window_seconds,
            "current_calls": len(self._calls),
            "total_waits": self.total_waits,
            "total_wait_seconds": round(self.total_wait_seconds, 3),
        }
