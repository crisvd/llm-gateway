"""One clock for the breaker, the cache TTL and the spend window, injectable so tests and the simulation are
deterministic (no sleeping, no flaky timing)."""
from __future__ import annotations

import time


class SystemClock:
    def now(self) -> float:
        return time.time()


class VirtualClock:
    def __init__(self, start: float = 1_000_000.0):
        self.t = start

    def now(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt
