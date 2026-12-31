"""Per-provider circuit breaker: closed -> (N consecutive failures) -> open -> (cooldown) -> half-open -> one probe.
The point is to stop paying the full timeout on every request while a provider is down."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class _State:
    failures: int = 0
    opened_at: float | None = None
    probing: bool = False


class Breakers:
    def __init__(self, failure_threshold: int, cooldown_s: float, clock, enabled: bool = True):
        self.threshold, self.cooldown, self.clock, self.enabled = failure_threshold, cooldown_s, clock, enabled
        self._s: dict[str, _State] = {}

    def _st(self, name: str) -> _State:
        return self._s.setdefault(name, _State())

    def state(self, name: str) -> str:
        s = self._st(name)
        if s.opened_at is None:
            return "closed"
        return "half-open" if self.clock.now() - s.opened_at >= self.cooldown else "open"

    def allow(self, name: str) -> bool:
        """May a request go to this provider now? In half-open exactly ONE probe is let through."""
        if not self.enabled:
            return True
        s = self._st(name)
        st = self.state(name)
        if st == "closed":
            return True
        if st == "half-open" and not s.probing:
            s.probing = True
            return True
        return False

    def abandon(self, name: str) -> None:
        """The attempt that `allow` let through ended without saying anything about the provider's health (no budget, a
        rejected request, a cancelled caller). Free the probe slot, or a half-open provider would stay blocked forever."""
        self._st(name).probing = False

    def success(self, name: str) -> None:
        s = self._st(name)
        s.failures, s.opened_at, s.probing = 0, None, False

    def failure(self, name: str) -> None:
        if not self.enabled:
            return
        s = self._st(name)
        s.failures += 1
        if s.probing or s.failures >= self.threshold:       # a failed probe re-opens at once
            s.opened_at, s.probing = self.clock.now(), False
