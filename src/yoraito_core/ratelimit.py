"""Client-side rate limiting per source account.

Intuit's published limits per company (realm) and app: 500 requests a minute
and 10 a second, with HTTP 429 and a 60-second wait when exceeded. Developers
report 429s below those numbers, so the defaults keep 10% headroom.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable


class RateLimiter:
    def __init__(
        self,
        per_minute: int = 450,
        per_second: int = 9,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.windows = ((60.0, per_minute), (1.0, per_second))
        self.clock = clock
        self.sleep = sleep
        self._calls: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def acquire(self, key: str) -> float:
        """Block until a call for ``key`` is allowed. Returns seconds waited."""
        waited = 0.0
        while True:
            with self._lock:
                now = self.clock()
                calls = self._calls[key]
                longest = self.windows[0][0]
                while calls and now - calls[0] >= longest:
                    calls.popleft()
                wait = 0.0
                for span, limit in self.windows:
                    recent = [t for t in calls if now - t < span]
                    if len(recent) >= limit:
                        wait = max(wait, span - (now - recent[-limit]))
                if wait <= 0:
                    calls.append(now)
                    return waited
            self.sleep(wait)
            waited += wait
