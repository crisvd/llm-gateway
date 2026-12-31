"""The request path: authenticate -> validate -> authorise the route -> mask PII -> cache -> (breaker, budget
reservation, provider) down the route's order -> settle -> audit.

Order is deliberate. Masking happens before the cache and before any provider so neither ever holds PII; the cache is
looked up before the budget so a hit costs nothing; the budget is RESERVED before the call (not checked) so
concurrent requests cannot overshoot a cap."""
from __future__ import annotations

import asyncio
import hmac
import os
import uuid
from dataclasses import dataclass, field

from . import pii
from .audit import AuditLog
from .breaker import Breakers
from .budget import Budget
from .cache import Cache, cache_key
from .clock import SystemClock
from .policy import NANO, Policy, ProviderSpec, hash_key
from .providers import ProviderError, messages_tokens

ROLES = {"system", "user", "assistant"}


@dataclass
class GatewayResult:
    status: int
    body: dict
    request_id: str
    headers: dict = field(default_factory=dict)
    latency_s: float = 0.0
    cost_nano: int = 0
    cache: str = "n/a"                  # hit | miss | bypass | n/a
    provider: str | None = None
    attempts: list = field(default_factory=list)


def _err(status: int, code: str, message: str, rid: str, **kw) -> GatewayResult:
    return GatewayResult(status, {"error": {"message": message, "type": code, "code": code}}, rid, **kw)


def _cost(spec: ProviderSpec, prompt_tokens: int, completion_tokens: int) -> int:
    return prompt_tokens * spec.in_nano_per_token + completion_tokens * spec.out_nano_per_token


class Gateway:
    def __init__(self, policy: Policy, providers: dict, clock=None, audit: AuditLog | None = None, secret: bytes | None = None):
        self.policy, self.providers = policy, providers
        self.clock = clock or SystemClock()
        self.audit = audit if audit is not None else AuditLog(policy.audit_path)
        self._secret = secret or os.urandom(32)            # keys the cache hash; per process, never stored
        self.breakers = Breakers(policy.breaker.failure_threshold, policy.breaker.cooldown_s, self.clock, policy.breaker.enabled)
        caps = {f"team:{t}": c for t, c in policy.team_caps_nano.items()}
        caps.update({f"key:{k.id}": k.daily_cap_nano for k in policy.keys.values() if k.daily_cap_nano is not None})
        self.budget = Budget(caps, policy.budget_window_s, self.clock)
        self.cache = Cache(policy.cache.ttl_s, policy.cache.max_entries_per_team, self.clock) if policy.cache.enabled else None
        missing = {p for r in policy.routes.values() for p in r} - set(providers)
        if missing:
            raise ValueError(f"no provider object for: {sorted(missing)}")

    # -- helpers -----------------------------------------------------------------------------------------------
    def _lookup(self, bearer: str | None):
        if not bearer:
            return None
        digest, found = hash_key(bearer), None
        for h, k in self.policy.keys.items():              # compare every stored hash, no early exit
            if hmac.compare_digest(h, digest):
                found = k
        return found

    def _validate(self, body):
        p = self.policy
        if not isinstance(body, dict):
            return "body must be a JSON object", 400
        msgs = body.get("messages")
        if not isinstance(msgs, list) or not msgs or len(msgs) > 100:
            return "messages must be a list of 1..100 items", 400
        for m in msgs:
            if (not isinstance(m, dict) or not isinstance(m.get("role"), str) or m["role"] not in ROLES
                    or not isinstance(m.get("content"), str)):
                return "each message needs a role (system|user|assistant) and a string content", 400
        if body.get("stream"):
            return "streaming is not supported by this gateway", 400
        mt = body.get("max_tokens", p.default_max_tokens)
        if isinstance(mt, bool) or not isinstance(mt, int) or not 1 <= mt <= p.max_max_tokens:
            return f"max_tokens must be an integer in 1..{p.max_max_tokens}", 400
        t = body.get("temperature", p.default_temperature)
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not 0 <= t <= 2:
            return "temperature must be a number in 0..2", 400
        if sum(len(m["content"]) for m in msgs) > p.max_input_chars:
            return f"input is longer than {p.max_input_chars} characters", 413
        if not isinstance(body.get("model", p.default_route), str):
            return "model must be a string (a route name)", 400
        try:
            "".join([body.get("model") or "", *(m["content"] for m in msgs)]).encode("utf-8")
        except UnicodeEncodeError:                         # "\ud800" is valid JSON but not text anyone can send on
            return "model and content must be valid Unicode text", 400
        return None

    def _audit(self, rid: str, res: GatewayResult, key=None, route=None, masked=None, tokens=(0, 0)) -> None:
        self.audit.write({
            "request_id": rid, "ts": round(self.clock.now(), 3), "key_id": key.id if key else None,
            "team": key.team if key else None, "route": route, "status": res.status, "error": res.body.get("error", {}).get("code"),
            "cache": res.cache, "provider": res.provider, "attempts": res.attempts,
            "prompt_tokens": tokens[0], "completion_tokens": tokens[1], "cost_nano": res.cost_nano,
            "pii_masked": dict(masked.counts) if masked else {}, "latency_s": round(res.latency_s, 3)})

    # -- the request path --------------------------------------------------------------------------------------
    async def handle(self, bearer: str | None, body, no_cache: bool = False) -> GatewayResult:
        p = self.policy
        rid = uuid.uuid4().hex
        key = self._lookup(bearer)
        if key is None:
            res = _err(401, "invalid_api_key", "invalid or missing API key", rid)
            self._audit(rid, res)
            return res
        bad = self._validate(body)
        if bad:
            res = _err(bad[1], "invalid_request", bad[0], rid)
            self._audit(rid, res, key)
            return res
        route = body.get("model") or p.default_route
        if route not in p.routes:
            res = _err(400, "unknown_route", f"unknown route '{route}'", rid)
            self._audit(rid, res, key)
            return res
        if route not in key.routes:
            res = _err(403, "route_not_allowed", f"this key may not use route '{route}'", rid)
            self._audit(rid, res, key, route)
            return res
        max_tokens = body.get("max_tokens", p.default_max_tokens)
        temperature = float(body.get("temperature", p.default_temperature))

        masked = pii.mask_messages(body["messages"])
        ckey = None
        cacheable = self.cache is not None and not no_cache and temperature <= p.cache.max_temperature
        if cacheable:
            ckey = cache_key(self._secret, key.team, route, masked.messages, max_tokens, temperature,
                             sorted(masked.mapping.values()), p.cache.normalize)
            hit = self.cache.get(key.team, ckey)
            if hit is not None:
                text = pii.restore(hit["text"], masked.mapping)
                res = self._ok(rid, route, hit["provider"], text, hit["pt"], hit["ct"], 0, "hit", 0.0, [])
                self._audit(rid, res, key, route, masked, (hit["pt"], hit["ct"]))
                return res

        scopes = [f"team:{key.team}", f"key:{key.id}"]
        order = p.routes[route][:1] if not p.fallback else p.routes[route]
        attempts, elapsed, blocked_by_budget = [], 0.0, False
        pt_est = messages_tokens(masked.messages)
        for name in order:
            spec, prov = p.providers[name], self.providers[name]
            if not self.breakers.allow(name):
                attempts.append({"provider": name, "outcome": "skipped_breaker_open"})
                continue
            reservation = self.budget.reserve(scopes, pt_est * spec.in_nano_per_token + max_tokens * spec.out_nano_per_token)
            if reservation is None:
                self.breakers.abandon(name)
                blocked_by_budget = True
                attempts.append({"provider": name, "outcome": "skipped_budget"})
                continue
            try:
                try:
                    r = await asyncio.wait_for(prov.complete(masked.messages, max_tokens, temperature, p.provider_timeout_s),
                                               p.provider_timeout_s + 1)       # a hard stop in case a provider ignores its own timeout
                except asyncio.TimeoutError:
                    raise ProviderError("timeout", True, p.provider_timeout_s + 1) from None
                except ProviderError:
                    raise
                except asyncio.CancelledError:                                 # the caller left: hold neither money nor probe
                    self.budget.release(reservation)
                    self.breakers.abandon(name)
                    raise
                except Exception:                                              # a bug in a provider is a failed attempt, not a crash
                    raise ProviderError("provider_internal_error", True, 0.0) from None
            except ProviderError as e:
                self.budget.release(reservation)
                elapsed += e.latency_s
                if e.retryable:
                    self.breakers.failure(name)
                else:                                                          # the request was wrong, not the provider
                    self.breakers.abandon(name)
                attempts.append({"provider": name, "outcome": e.kind, "latency_s": round(e.latency_s, 3)})
                if not e.retryable:
                    res = _err(400, "provider_rejected", f"provider '{name}' rejected the request ({e.kind})", rid,
                               latency_s=elapsed, attempts=attempts)
                    self._audit(rid, res, key, route, masked)
                    return res
                continue
            cost = _cost(spec, r.prompt_tokens, r.completion_tokens)
            self.budget.settle(reservation, cost)
            self.breakers.success(name)
            elapsed += r.latency_s
            attempts.append({"provider": name, "outcome": "ok", "latency_s": round(r.latency_s, 3)})
            if ckey is not None:
                self.cache.put(key.team, ckey, {"text": r.text, "provider": name, "pt": r.prompt_tokens, "ct": r.completion_tokens})
            text = pii.restore(r.text, masked.mapping)
            res = self._ok(rid, route, name, text, r.prompt_tokens, r.completion_tokens, cost,
                           "miss" if cacheable else "bypass", elapsed, attempts)
            self._audit(rid, res, key, route, masked, (r.prompt_tokens, r.completion_tokens))
            return res
        if blocked_by_budget and not any(a["outcome"] not in ("skipped_budget", "skipped_breaker_open") for a in attempts):
            res = _err(429, "budget_exceeded", "spending cap reached for this key or team", rid, latency_s=elapsed, attempts=attempts)
        else:
            res = _err(502, "all_providers_failed", "no provider on this route could serve the request", rid,
                       latency_s=elapsed, attempts=attempts)
        self._audit(rid, res, key, route, masked)
        return res

    def _ok(self, rid, route, provider, text, pt, ct, cost, cache, latency, attempts) -> GatewayResult:
        body = {"id": f"chatcmpl-{rid}", "object": "chat.completion", "created": int(self.clock.now()), "model": route,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct}}
        headers = {"X-Request-Id": rid, "X-Gateway-Cache": cache, "X-Gateway-Provider": provider,
                   "X-Gateway-Cost-Usd": f"{cost / NANO:.9f}"}
        return GatewayResult(200, body, rid, headers, latency, cost, cache, provider, attempts)
