"""Audit trail: one JSON line per request, hash-chained so that editing, deleting or reordering a line
that has a successor is detectable. Cutting lines off the END is not: compare the last hash with a copy kept elsewhere.

It records WHO (key id, team), WHAT HAPPENED (route, each provider attempt and its outcome, cache hit, tokens, cost,
how many PII values were masked and of which kind) and a request id. It never records the prompt, the answer or any
masked value: the safest PII in a log is the PII that is not there."""
from __future__ import annotations

import hashlib
import json
import threading
from collections import deque
from pathlib import Path


class AuditLog:
    def __init__(self, path: str = "", keep: int = 100_000):
        self.path = Path(path) if path else None
        self.records: deque[dict] = deque(maxlen=keep)
        self._prev = self._resume()
        self._lock = threading.Lock()

    def _resume(self) -> str:
        """A restart continues the chain of the existing file; starting again from zeros would look like tampering."""
        last = b""
        if self.path and self.path.exists():
            with open(self.path, "rb") as f:
                for line in f:
                    last = line
        return hashlib.sha256(last.rstrip(b"\r\n")).hexdigest() if last else "0" * 64

    def write(self, record: dict) -> None:
        with self._lock:
            record = dict(record, prev=self._prev)
            line = json.dumps(record, sort_keys=True, ensure_ascii=False)
            self._prev = hashlib.sha256(line.encode("utf-8")).hexdigest()
            self.records.append(record)
            if self.path:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")


def verify_chain(lines: list[str]) -> int | None:
    """Index of the first line whose predecessor hash does not match, or None if the chain is intact."""
    prev = "0" * 64
    for i, line in enumerate(lines):
        if json.loads(line).get("prev") != prev:
            return i
        prev = hashlib.sha256(line.encode("utf-8")).hexdigest()
    return None
