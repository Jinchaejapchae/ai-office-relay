"""상태가 바뀌면 연결된 앱에 바로 알려 주는 통로(SSE)."""

import asyncio
import threading

from common import now_iso


class EventHub:
    """Thread-safe in-memory SSE fan-out hub for sub-100ms push updates."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subs: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()
        self._seq = 0

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=32)
        with self._lock:
            self._subs.add((loop, q))
        return q

    def unsubscribe(self, loop: asyncio.AbstractEventLoop, q: asyncio.Queue) -> None:
        with self._lock:
            self._subs.discard((loop, q))

    def notify(self, kind: str = "state") -> None:
        with self._lock:
            self._seq += 1
            payload = {"seq": self._seq, "kind": kind, "at": now_iso()}
            subs = list(self._subs)
        for loop, q in subs:
            def _push(queue=q, msg=payload):
                if queue.full():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    queue.put_nowait(msg)
                except asyncio.QueueFull:
                    pass
            try:
                loop.call_soon_threadsafe(_push)
            except RuntimeError:
                pass


event_hub = EventHub()
