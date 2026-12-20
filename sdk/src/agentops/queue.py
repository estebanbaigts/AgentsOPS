"""Bounded in memory sink for ingest items. Step 2 adds the thread that sends them."""

import queue
import threading
from typing import Any

Item = dict[str, Any]


class Sink:
    def __init__(self, max_size: int) -> None:
        self._queue: queue.Queue[Item] = queue.Queue(max_size)
        self._lock = threading.Lock()
        self.dropped = 0

    def put(self, item: Item) -> bool:
        """Never blocks the caller: a full queue drops the new item and counts it."""
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            with self._lock:
                self.dropped += 1
            return False
        return True

    def drain(self) -> list[Item]:
        items: list[Item] = []
        while True:
            try:
                items.append(self._queue.get_nowait())
            except queue.Empty:
                return items
