"""Rate limiting: global and per-destination windows, thread-safe."""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable


class RateLimiterInterrupted(Exception):
    """Raised when shutdown interrupts a rate-limiter wait."""


@dataclass
class WindowLimiter:
    max_posts: int
    window_seconds: int
    _timestamps: deque = field(default_factory=deque)

    def delay_until_allowed(self, now: float | None = None) -> float:
        now = time.time() if now is None else now
        cutoff = now - self.window_seconds
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()
        if self.max_posts <= 0 or len(self._timestamps) < self.max_posts:
            return 0.0
        return max(0.0, self._timestamps[0] + self.window_seconds - now)

    def record(self, now: float | None = None) -> None:
        self._timestamps.append(time.time() if now is None else now)


class RateLimiter:
    """Applies the global limit and the per-destination limit.

    Configuration is re-read on every acquire so panel changes take effect
    without restarting workers. Pruning, checking, and recording happen in a
    single critical section to avoid a TOCTOU window between publishers.
    """

    def __init__(
        self,
        global_settings: Callable[[], dict],
        destination_limits: Callable[[int], tuple[int, int] | None],
        stop_event: threading.Event | None = None,
    ) -> None:
        self._global_settings = global_settings
        self._destination_limits = destination_limits
        self._lock = threading.Lock()
        self._global = WindowLimiter(max_posts=60, window_seconds=3600)
        self._per_destination: dict[int, WindowLimiter] = {}
        self._stop_event = stop_event

    def _configure_global(self) -> None:
        config = self._global_settings() or {}
        max_posts = max(1, int(config.get("max_posts", 60)))
        window = max(1, int(config.get("window_seconds", 3600)))
        if self._global.max_posts != max_posts or self._global.window_seconds != window:
            self._global = WindowLimiter(max_posts=max_posts, window_seconds=window)

    def _limiter_for(self, destination_id: int) -> WindowLimiter:
        limits = self._destination_limits(destination_id)
        if limits is None:
            return WindowLimiter(max_posts=0, window_seconds=0)  # no limit
        max_posts, window = limits
        limiter = self._per_destination.get(destination_id)
        if limiter is None or limiter.max_posts != max_posts or limiter.window_seconds != window:
            limiter = WindowLimiter(max_posts=max_posts, window_seconds=window)
            self._per_destination[destination_id] = limiter
        return limiter

    def _next_delay(self, destination_id: int) -> float:
        destination = self._limiter_for(destination_id)
        delays = [self._global.delay_until_allowed()]
        if destination.max_posts > 0:
            delays.append(destination.delay_until_allowed())
        return max(delays)

    def delay_until_allowed(self, destination_id: int) -> float:
        """Seconds to wait before the next publish is permitted (no side effects)."""
        with self._lock:
            self._configure_global()
            return self._next_delay(destination_id)

    def try_acquire(self, destination_id: int) -> bool:
        """Atomically reserve a slot. Returns False if the caller must wait."""
        with self._lock:
            self._configure_global()
            if self._next_delay(destination_id) > 0:
                return False
            self._global.record()
            destination = self._limiter_for(destination_id)
            if destination.max_posts > 0:
                destination.record()
            return True

    def _wait(self, seconds: float) -> None:
        if seconds <= 0:
            return
        if self._stop_event is not None:
            if self._stop_event.wait(timeout=seconds):
                raise RateLimiterInterrupted("shutdown requested during rate-limit wait")
        else:
            time.sleep(seconds)

    def acquire(self, destination_id: int, extra_delay: float = 0.0) -> float:
        """Block until a publish slot is free; returns total seconds waited."""
        waited = 0.0
        while True:
            started = time.monotonic()
            if self.try_acquire(destination_id):
                waited += time.monotonic() - started
                break
            delay = self.delay_until_allowed(destination_id)
            self._wait(min(max(delay, 0.05), 5.0))
            waited += time.monotonic() - started
        if extra_delay > 0:
            self._wait(extra_delay)
            waited += extra_delay
        return waited
