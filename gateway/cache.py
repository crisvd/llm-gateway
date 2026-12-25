"""Response cache, one namespace PER TEAM.

A cache shared between teams is a data leak waiting to happen: team B asks the same question as team A and is served
A's answer (which may carry A's context). So the team is part of the lookup, not just a tag, and every team has its own
size limit, so one noisy team cannot evict another's entries either. The cost of this isolation is a lower hit rate;
the simulation measures how much."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import unicodedata
from collections import OrderedDict


def normalize_text(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).casefold()
    s = re.sub(r"\s+", " ", s).strip()
    return re.sub(r"[\s.!?¿¡]+$", "", s)


class Cache:
    def __init__(self, ttl_s: float, max_entries_per_team: int, clock):
        self.ttl, self.max, self.clock = ttl_s, max_entries_per_team, clock
        self._d: dict[str, OrderedDict[str, tuple[float, dict]]] = {}
        self.hits = self.misses = 0

    def get(self, team: str, key: str):
        ns = self._d.get(team)
        item = ns.get(key) if ns else None
        if item is None or self.clock.now() - item[0] > self.ttl:
            if item is not None:
                del ns[key]
            self.misses += 1
            return None
        ns.move_to_end(key)
        self.hits += 1
        return item[1]

    def put(self, team: str, key: str, value: dict) -> None:
        ns = self._d.setdefault(team, OrderedDict())
        ns[key] = (self.clock.now(), value)
        ns.move_to_end(key)
        while len(ns) > self.max:
            ns.popitem(last=False)

    def size(self, team: str) -> int:
        return len(self._d.get(team, ()))


def cache_key(secret: bytes, team: str, route: str, messages: list[dict], max_tokens: int, temperature: float,
              pii_values: list[str], normalize: bool) -> str:
    """HMAC over (team, route, params, MASKED messages, the PII values). Two prompts that differ only in the RUT inside
    them must not share an answer (the answer may depend on it), and the key must not let anyone recover the RUT, hence a
    keyed hash of the values instead of the values."""
    msgs = [{"role": m["role"], "content": normalize_text(m["content"]) if normalize else m["content"]} for m in messages]
    blob = json.dumps({"team": team, "route": route, "mt": max_tokens, "t": temperature, "m": msgs, "p": pii_values},
                      sort_keys=True, ensure_ascii=False)
    return hmac.new(secret, blob.encode("utf-8"), hashlib.sha256).hexdigest()
