"""In-process pub/sub event bus powering the admin panel's live updates."""
from __future__ import annotations

import queue
import threading
import time
from typing import Any


class EventBus:
    def __init__(self, max_backlog: int = 200) -> None:
        self._subscribers: dict[int, queue.Queue] = {}
        self._lock = threading.Lock()
        self._next_id = 0
        self.max_backlog = max_backlog

    def subscribe(self) -> tuple[int, queue.Queue]:
        with self._lock:
            self._next_id += 1
            subscriber_id = self._next_id
            q: queue.Queue = queue.Queue(maxsize=self.max_backlog)
            self._subscribers[subscriber_id] = q
            return subscriber_id, q

    def unsubscribe(self, subscriber_id: int) -> None:
        with self._lock:
            self._subscribers.pop(subscriber_id, None)

    def publish(self, event_type: str, payload: dict[str, Any] | None = None) -> None:
        event = {"type": event_type, "payload": payload or {}, "ts": time.time()}
        with self._lock:
            subscribers = list(self._subscribers.items())
        for _sid, q in subscribers:
            try:
                q.put_nowait(event)
            except queue.Full:
                # Slow consumer: drop oldest event to keep the stream alive.
                try:
                    q.get_nowait()
                    q.put_nowait(event)
                except (queue.Empty, queue.Full):
                    pass

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)


bus = EventBus()


def emit(event_type: str, payload: dict[str, Any] | None = None) -> None:
    bus.publish(event_type, payload)
