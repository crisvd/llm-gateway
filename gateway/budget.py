"""Spend caps with RESERVE -> SETTLE.

Checking "spent < cap" and adding the cost afterwards is a race: fifty requests that arrive together all see the same
`spent`, all pass, and the cap is exceeded by 49 requests. Here the worst-case cost of a request is reserved
(atomically, on every scope it counts against: its key and its team) BEFORE the provider is called, then replaced by the
real cost afterwards, or released if the call failed. Money is integer nano-USD."""
from __future__ import annotations

import threading
from dataclasses import dataclass, field


@dataclass
class Reservation:
    scopes: tuple[str, ...]
    amount: int
    window: int
    done: bool = False


class Budget:
    def __init__(self, caps: dict[str, int], window_s: float, clock):
        self.caps, self.window_s, self.clock = dict(caps), window_s, clock
        self._used: dict[str, int] = {}              # committed + reserved, per scope, in the current window
        self._window = self._idx()
        self._lock = threading.Lock()

    def _idx(self) -> int:
        return int(self.clock.now() // self.window_s)

    def _roll(self) -> None:
        w = self._idx()
        if w != self._window:
            self._window, self._used = w, {}

    def reserve(self, scopes: list[str], amount: int) -> Reservation | None:
        """All scopes or none. Scopes without a cap are unlimited."""
        with self._lock:
            self._roll()
            for s in scopes:
                cap = self.caps.get(s)
                if cap is not None and self._used.get(s, 0) + amount > cap:
                    return None
            for s in scopes:
                self._used[s] = self._used.get(s, 0) + amount
            return Reservation(tuple(scopes), amount, self._window)

    def settle(self, r: Reservation, actual: int) -> None:
        with self._lock:
            if r.done:
                return
            r.done = True
            self._roll()
            if r.window != self._window:             # the window rolled while the call was in flight: nothing to fix
                return
            for s in r.scopes:
                self._used[s] = max(0, self._used.get(s, 0) - r.amount + actual)

    def release(self, r: Reservation) -> None:
        self.settle(r, 0)

    def used(self, scope: str) -> int:
        with self._lock:
            self._roll()
            return self._used.get(scope, 0)

    def remaining(self, scope: str) -> int | None:
        cap = self.caps.get(scope)
        return None if cap is None else max(0, cap - self.used(scope))
