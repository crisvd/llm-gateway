"""Providers. `SimProvider` is deterministic and offline (latency, failures and prices are injectable) and is the
default; `OpenAICompatProvider` speaks the OpenAI chat-completions dialect over an injectable httpx transport and is
tested ONLY with a fake transport here, so nothing in this repository calls a real provider or costs money."""
from __future__ import annotations

import asyncio
import hashlib
import math
import random
from dataclasses import dataclass

import httpx

from .policy import ProviderSpec


def est_tokens(text: str) -> int:
    """~4 characters per token. A budget needs a conservative estimate, not a tokenizer."""
    return max(1, math.ceil(len(text) / 4))


def messages_tokens(messages: list[dict]) -> int:
    return sum(est_tokens(m["content"]) + 3 for m in messages)


class ProviderError(Exception):
    def __init__(self, kind: str, retryable: bool, latency_s: float, status: int | None = None):
        super().__init__(kind)
        self.kind, self.retryable, self.latency_s, self.status = kind, retryable, latency_s, status


@dataclass
class ProviderResult:
    text: str
    prompt_tokens: int
    completion_tokens: int
    latency_s: float


class SimProvider:
    """Deterministic fake. Failures: `fail_rate` (seeded) and `down_windows` = [(start, end, "timeout" | "error")] in
    clock time. The answer echoes the start of the last user message so tests can see what the provider RECEIVED."""

    def __init__(self, spec: ProviderSpec, clock, seed: int = 0, fail_rate: float = 0.0, down_windows=(),
                 real_delay_s: float = 0.0, timeout_s: float = 2.0):
        self.spec, self.clock, self.fail_rate = spec, clock, fail_rate
        self.down_windows, self.real_delay_s, self.timeout_s = list(down_windows), real_delay_s, timeout_s
        self._rng = random.Random(f"{spec.name}:{seed}")
        self.calls = 0
        self.received: list[list[dict]] = []

    async def complete(self, messages: list[dict], max_tokens: int, temperature: float, timeout_s: float) -> ProviderResult:
        self.calls += 1
        self.received.append([dict(m) for m in messages])
        now = self.clock.now()
        for start, end, mode in self.down_windows:
            if start <= now < end:
                if mode == "timeout":
                    raise ProviderError("timeout", True, timeout_s)
                raise ProviderError("http_503", True, 0.05, 503)
        if self.fail_rate and self._rng.random() < self.fail_rate:
            raise ProviderError("http_500", True, 0.05, 500)
        if self.real_delay_s:
            await asyncio.sleep(self.real_delay_s)
        last = messages[-1]["content"]
        h = int(hashlib.sha256((self.spec.name + last).encode()).hexdigest(), 16)
        completion = min(max_tokens, 20 + h % max(1, max_tokens))
        latency = self.spec.latency_s * (0.8 + 0.4 * ((h >> 8) % 100) / 100) + completion * 0.002
        return ProviderResult(f"[{self.spec.name}] re: {last[:80]}", messages_tokens(messages), completion, latency)


class OpenAICompatProvider:
    """Adapter for any OpenAI-compatible endpoint. Which errors are worth a fallback is decided here: timeouts, 429 and
    5xx are (another provider may succeed); other 4xx are not (the request itself is wrong; the next provider would
    reject it too). The API key comes from an environment variable named in the policy and never appears in logs."""

    def __init__(self, spec: ProviderSpec, api_key: str, transport: httpx.AsyncBaseTransport | None = None):
        self.spec, self._key, self._transport = spec, api_key, transport

    async def complete(self, messages: list[dict], max_tokens: int, temperature: float, timeout_s: float) -> ProviderResult:
        body = {"model": self.spec.model, "messages": messages, "max_tokens": max_tokens, "temperature": temperature}
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=timeout_s) as c:
                r = await c.post(self.spec.base_url.rstrip("/") + "/chat/completions", json=body,
                                 headers={"Authorization": f"Bearer {self._key}"})
        except httpx.TimeoutException:
            raise ProviderError("timeout", True, timeout_s) from None
        except httpx.HTTPError:
            raise ProviderError("network_error", True, loop.time() - t0) from None
        latency = loop.time() - t0
        if r.status_code == 429 or r.status_code >= 500:
            raise ProviderError(f"http_{r.status_code}", True, latency, r.status_code)
        if r.status_code >= 400:
            raise ProviderError(f"http_{r.status_code}", False, latency, r.status_code)
        try:
            j = r.json()
            text = j["choices"][0]["message"]["content"]
            if not isinstance(text, str):                  # null content: a refusal or a tool call, neither supported here
                raise TypeError("content is not text")
            u = j["usage"]
            return ProviderResult(text, int(u["prompt_tokens"]), int(u["completion_tokens"]), latency)
        except (ValueError, KeyError, IndexError, TypeError):
            raise ProviderError("bad_response", True, latency) from None
