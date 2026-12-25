"""A seeded synthetic workload and the experiments behind reports/savings.md.

EVERYTHING HERE IS SYNTHETIC: the prices are illustrative, the prompts are templates, the traffic mix and the outage are
chosen by me, latencies are formulas. The numbers show how the mechanisms behave (and how large the effects are under
these assumptions); they are not a bill, and they say nothing about answer quality, which this repository never measures."""
from __future__ import annotations

import asyncio
import copy
import random
import statistics
from contextlib import contextmanager
from dataclasses import dataclass

import yaml

from . import core
from .audit import AuditLog
from .clock import VirtualClock
from .core import Gateway
from .factory import build_providers
from .policy import NANO, parse_policy

SECRETS = {"alpha": "demo-alpha", "beta": "demo-beta", "gamma": "demo-gamma"}
ADJ = ["late", "damaged", "perfect", "confusing", "cheap", "broken", "great", "slow", "noisy", "elegant", "faulty", "tiny",
       "huge", "fragile", "cold", "warm", "expensive", "useless", "lovely", "dull"]
NOUN = ["delivery", "box", "screen", "battery", "manual", "charger", "invoice", "support call", "app", "keyboard",
        "packaging", "refund", "warranty", "website", "update"]
SYSTEM = ["billing", "inventory", "payroll", "CRM", "reporting", "auth", "search", "ETL", "queue", "ledger"]
TARGET = ["PostgreSQL 16", "a managed cloud database", "an event-driven design", "a new data warehouse", "Kubernetes"]
DEFAULT_TPL = ["Classify the sentiment of this review: the {n} was {a}", "Extract the key complaint from: the {n} was {a}",
               "Translate to English: el {n} estaba {a}", "Summarize in one line: the {n} was {a} and nobody answered",
               "Is this a complaint or a question? the {n} was {a}"]


@dataclass
class Req:
    t: float
    team: str
    cls: str                 # "default" | "reasoning"
    text: str
    max_tokens: int
    has_pii: bool


def _rut(n: int) -> str:
    digits = str(10_000_000 + n * 7919 % 80_000_000)
    s, f = 0, 2
    for ch in reversed(digits):
        s += int(ch) * f
        f = 2 if f == 7 else f + 1
    dv = 11 - s % 11
    dv = "0" if dv == 11 else "K" if dv == 10 else str(dv)
    d = f"{int(digits):,}".replace(",", ".")
    return f"{d}-{dv}"


def build_workload(n: int = 6000, seed: int = 7, gap_s: float = 0.2) -> list[Req]:
    rng = random.Random(seed)
    default_pool = [DEFAULT_TPL[i % 5].format(n=NOUN[(i // 5) % len(NOUN)], a=ADJ[(i * 7) % len(ADJ)] + ("" if i < 75 else f" no.{i}"))
                    for i in range(300)]
    reasoning_pool = [f"Plan the migration of the {SYSTEM[i % 10]} system (variant {i}) to {TARGET[(i // 10) % 5]}, listing risks and a rollback for each phase"
                      for i in range(100)]
    zipf = lambda k: [1 / (r + 1) ** 1.1 for r in range(k)]
    wd, wr = zipf(len(default_pool)), zipf(len(reasoning_pool))
    ruts = [_rut(i) for i in range(200)]
    out, t = [], 0.0
    for _ in range(n):
        t += gap_s
        cls = "default" if rng.random() < 0.70 else "reasoning"
        base = rng.choices(default_pool, wd)[0] if cls == "default" else rng.choices(reasoning_pool, wr)[0]
        if rng.random() < 0.25:                                    # surface variants of the same question
            v = rng.choice(["lower", "upper", "q", "dot", "space"])
            base = {"lower": base.lower(), "upper": base.upper(), "q": base + " ?", "dot": base + ".", "space": base.replace(" ", "  ", 2)}[v]
        pii = rng.random() < 0.10
        if pii:
            base += f". Cliente: {rng.choice(ruts)}"
        team = rng.choices(["alpha", "beta", "gamma"], [0.5, 0.3, 0.2])[0]
        out.append(Req(t, team, cls, base, 128 if cls == "default" else 512, pii))
    return out


# -- running a workload ------------------------------------------------------------------------------------------
def _policy_dict(base_path: str, edit=None, cache_on=True, normalize=True, fallback=True, breaker=True) -> dict:
    d = yaml.safe_load(open(base_path, encoding="utf-8"))
    for t in d["teams"].values():
        t["daily_cap_usd"] = 1_000_000
    for k in d["keys"]:
        k["routes"] = list(d["routes"])
        k.pop("daily_cap_usd", None)
    d["cache"].update(enabled=cache_on, normalize=normalize)
    d["breaker"]["enabled"] = breaker
    d["routing"]["fallback"] = fallback
    if edit:
        edit(d)
    return d


@contextmanager
def _shared_cache():
    """ONLY for measuring what team isolation costs: pretend every team is one team. Never used by the service."""
    original = core.cache_key
    core.cache_key = lambda secret, team, *a, **k: original(secret, "*", *a, **k)
    try:
        yield
    finally:
        core.cache_key = original


@dataclass
class Metrics:
    n: int = 0
    ok: int = 0
    failed: int = 0
    cost_usd: float = 0.0
    hits: int = 0
    lat_p50: float = 0.0
    lat_p95: float = 0.0
    lat_max: float = 0.0
    wasted_s: float = 0.0
    breaker_skips: int = 0
    fell_back: int = 0
    by_provider: dict | None = None
    hit_rate_pii: float = 0.0
    hit_rate_plain: float = 0.0


def run(base_path: str, reqs: list[Req], model=lambda r: r.cls, sim_kwargs=None, shared=False, lat_class=None, **pol) -> Metrics:
    async def go():
        clock = VirtualClock()
        policy = parse_policy(_policy_dict(base_path, **pol))
        provs = build_providers(policy, clock, sim_kwargs=sim_kwargs or {})
        gw = Gateway(policy, provs, clock=clock, audit=AuditLog(keep=10), secret=b"sim" * 8)
        if shared:                                    # one namespace for everybody (the hash AND the lookup)
            og, op = gw.cache.get, gw.cache.put
            gw.cache.get = lambda team, key: og("*", key)
            gw.cache.put = lambda team, key, v: op("*", key, v)
        start, res = clock.now(), []
        for r in reqs:
            clock.t = start + r.t
            res.append(await gw.handle(SECRETS[r.team], {"model": model(r), "messages": [{"role": "user", "content": r.text}],
                                                         "max_tokens": r.max_tokens}))
        return res
    if shared:
        with _shared_cache():
            res = asyncio.run(go())
    else:
        res = asyncio.run(go())
    m = Metrics(n=len(res), by_provider={})
    lats, hp, hn, pn, nn = [], 0, 0, 0, 0
    for r, q in zip(res, reqs):
        if r.status == 200:
            m.ok += 1
            if lat_class is None or q.cls == lat_class:
                lats.append(r.latency_s)
            m.cost_usd += r.cost_nano / NANO
            m.by_provider[r.provider] = m.by_provider.get(r.provider, 0) + 1
            if r.cache == "hit":
                m.hits += 1
        else:
            m.failed += 1
        for a in r.attempts:
            if a["outcome"] == "skipped_breaker_open":
                m.breaker_skips += 1
            elif a["outcome"] != "ok":
                m.wasted_s += a.get("latency_s", 0.0)
        if r.status == 200 and len(r.attempts) > 1:
            m.fell_back += 1
        if q.has_pii:
            pn += 1; hp += r.cache == "hit"
        else:
            nn += 1; hn += r.cache == "hit"
    lats.sort()
    q = lambda p: lats[min(len(lats) - 1, int(p * len(lats)))] if lats else 0.0
    m.lat_p50, m.lat_p95, m.lat_max = q(0.50), q(0.95), (lats[-1] if lats else 0.0)
    m.hit_rate_pii, m.hit_rate_plain = hp / max(1, pn), hn / max(1, nn)
    return m


def outage(mode: str, start: float, end: float) -> dict:
    t0 = VirtualClock().now()
    return {"small": {"down_windows": [(t0 + start, t0 + end, mode)]}}


def burst_cap_test(base_path: str, cap_usd: float = 0.0004, concurrent: int = 200) -> dict:
    """200 simultaneous requests against a cap that covers ~10 of them: reserve-then-settle versus check-then-add."""
    async def go():
        clock = VirtualClock()
        d = _policy_dict(base_path, edit=lambda d: d["teams"]["beta"].update(daily_cap_usd=cap_usd))
        policy = parse_policy(d)
        provs = build_providers(policy, clock, sim_kwargs={n: {"real_delay_s": 0.01} for n in policy.providers})
        gw = Gateway(policy, provs, clock=clock, audit=AuditLog(keep=10), secret=b"sim" * 8)
        rs = await asyncio.gather(*[gw.handle("demo-beta", {"messages": [{"role": "user", "content": f"unique request {i}"}],
                                                            "max_tokens": 100}) for i in range(concurrent)])
        reserved = (sum(r.status == 200 for r in rs), sum(r.cost_nano for r in rs) / NANO)
        # the naive version: read what has been SETTLED, decide, call, add afterwards
        spent, admitted, cap = 0, 0, int(cap_usd * NANO)
        spec, prov = policy.providers["small"], provs["small"]

        async def naive(i):
            nonlocal spent, admitted
            if spent >= cap:
                return
            admitted += 1
            r = await prov.complete([{"role": "user", "content": f"unique request {i}"}], 100, 0.0, 2.0)
            spent += r.prompt_tokens * spec.in_nano_per_token + r.completion_tokens * spec.out_nano_per_token
        await asyncio.gather(*[naive(i) for i in range(concurrent)])
        return {"cap_usd": cap_usd, "concurrent": concurrent, "reserve_admitted": reserved[0], "reserve_spent_usd": reserved[1],
                "naive_admitted": admitted, "naive_spent_usd": spent / NANO}
    return asyncio.run(go())


# -- the report --------------------------------------------------------------------------------------------------
def _pct(a, b):
    return f"{(1 - a / b) * 100:.1f}%" if b else "n/a"


def build_report(base_path: str, n: int = 6000, seed: int = 7) -> tuple[str, dict]:
    reqs = build_workload(n, seed)
    dur = reqs[-1].t
    nd = sum(r.cls == "default" for r in reqs)
    npii = sum(r.has_pii for r in reqs)
    R: dict = {"n": n, "seed": seed}
    # 1. routing (cache off, so the effect is only routing)
    a = run(base_path, reqs, model=lambda r: "premium-only", cache_on=False)
    b = run(base_path, reqs, cache_on=False)
    R["routing"] = {"always_premium_usd": a.cost_usd, "routed_usd": b.cost_usd, "by_provider": b.by_provider}
    # 2. cache
    c0 = b
    c1 = run(base_path, reqs, normalize=False)
    c2 = run(base_path, reqs, normalize=True)
    c3 = run(base_path, reqs, normalize=True, shared=True)
    R["cache"] = {"off_usd": c0.cost_usd, "exact_hits": c1.hits, "exact_usd": c1.cost_usd, "norm_hits": c2.hits, "norm_usd": c2.cost_usd,
                  "shared_hits": c3.hits, "shared_usd": c3.cost_usd, "norm_hit_pii": c2.hit_rate_pii, "norm_hit_plain": c2.hit_rate_plain}
    both = run(base_path, reqs, normalize=True)
    R["total"] = {"baseline_usd": a.cost_usd, "gateway_usd": both.cost_usd}
    # 3. outages
    third = (dur * 0.25, dur * 0.45)          # a 20%-of-the-run outage of the cheap provider
    out = {}
    ref = run(base_path, reqs, cache_on=False)
    for mode in ("timeout", "error"):
        sk = outage(mode, *third)
        out[mode] = {"no fallback, no breaker (a plain proxy)": run(base_path, reqs, cache_on=False, sim_kwargs=sk, fallback=False, breaker=False, lat_class="default"),
                     "fallback only": run(base_path, reqs, cache_on=False, sim_kwargs=sk, fallback=True, breaker=False, lat_class="default"),
                     "fallback + breaker (default)": run(base_path, reqs, cache_on=False, sim_kwargs=sk, fallback=True, breaker=True, lat_class="default")}
    R["outage"] = {m: {k: vars(v) for k, v in d.items()} for m, d in out.items()}
    burst = burst_cap_test(base_path)
    R["burst"] = burst

    L = []
    L.append("# Savings report (generated by `python -m gateway report`)\n")
    L.append(f"> **Synthetic, not a bill.** {n} requests from a seeded generator (seed {seed}), one every 0.2 s of virtual time ({dur:.0f} s), "
             f"3 teams (50/30/20%), {nd} `default` requests (short answers, up to 128 output tokens) and {n - nd} `reasoning` requests (up to 512). "
             f"{npii} requests ({npii / n:.0%}) contain a Chilean RUT. Prices are the illustrative ones in `config/policy.yaml` "
             "(small $0.10/$0.40, standard $1/$4, premium $5/$25 per million input/output tokens). Latencies are a formula. "
             "**Answer quality is not measured anywhere in this repository**: every saving below assumes the cheaper provider's answer is "
             "acceptable for the class of request routed to it, which I did not test.\n")
    L.append("## 1. Routing: cheap-first for `default`, premium-first for `reasoning` (cache off)\n")
    L.append("| Policy | Cost (USD) | Saving |\n|---|---:|---:|")
    L.append(f"| every request to `premium` | {a.cost_usd:.4f} | - |")
    L.append(f"| routed by class (`default` -> small, `reasoning` -> premium) | {b.cost_usd:.4f} | {_pct(b.cost_usd, a.cost_usd)} |\n")
    L.append(f"Answers served by provider: {b.by_provider}. The saving comes from the {nd / n:.0%} of traffic that is `default`; "
             "if your traffic is mostly hard requests the saving shrinks accordingly, and if the cheap provider's answers are not good enough it is not a saving at all.\n")
    L.append("## 2. Cache (routing on)\n")
    L.append(f"**Read the hit rates as an upper-ish bound:** the workload has only {300 + 100} distinct base prompts for {n} requests (popularity ~ 1/rank^1.1), so repetition is high by construction. "
             "A support bot with canned questions may look like this; an assistant answering free-form questions will not.\n")
    L.append("| Cache | Hits | Hit rate | Cost (USD) | Saving vs no cache |\n|---|---:|---:|---:|---:|")
    L.append(f"| off | 0 | 0% | {c0.cost_usd:.4f} | - |")
    L.append(f"| exact text, per team | {c1.hits} | {c1.hits / n:.1%} | {c1.cost_usd:.4f} | {_pct(c1.cost_usd, c0.cost_usd)} |")
    L.append(f"| normalised text, per team (default) | {c2.hits} | {c2.hits / n:.1%} | {c2.cost_usd:.4f} | {_pct(c2.cost_usd, c0.cost_usd)} |")
    L.append(f"| normalised, ONE cache shared by all teams (**unsafe, measurement only**) | {c3.hits} | {c3.hits / n:.1%} | {c3.cost_usd:.4f} | {_pct(c3.cost_usd, c0.cost_usd)} |\n")
    L.append(f"* Normalisation (case, spacing, trailing punctuation) adds {c2.hits - c1.hits} hits over exact matching in this workload, which has {25}% surface variants by construction. "
             "It also means two prompts that differ only in case or punctuation get the same answer; for tasks where that matters, turn it off (`cache.normalize: false`).")
    L.append(f"* **What team isolation costs:** a shared cache would have served {c3.hits - c2.hits} more hits ({(c3.hits - c2.hits) / n:.1%} of requests) and saved "
             f"${c2.cost_usd - c3.cost_usd:.4f} more, at the price of letting one team receive another team's answers. I take the isolation and pay that price.")
    L.append(f"* **What PII masking costs the cache:** hit rate for requests with a RUT is {c2.hit_rate_pii:.1%}, for the rest {c2.hit_rate_plain:.1%}. "
             "The cache key includes a keyed hash of the masked values, because an answer may depend on the RUT, so a different RUT is a different entry.\n")
    L.append(f"**Both together** (routing + normalised per-team cache) cost ${both.cost_usd:.4f} against ${a.cost_usd:.4f} for always-premium: **{_pct(both.cost_usd, a.cost_usd)} less**, under every assumption above.\n")
    L.append(f"## 3. A provider outage: `small` is down from t={third[0]:.0f}s to t={third[1]:.0f}s (20% of the run), cache off\n")
    L.append(f"Reference without an outage: cost ${ref.cost_usd:.4f}, p95 latency {ref.lat_p95:.2f} s. Two failure modes: **timeout** (the provider hangs for the full 2 s timeout) and **error** (it answers HTTP 503 at once).\n")
    for mode in ("timeout", "error"):
        L.append(f"**{mode}** (latency covers only the requests that got an answer; a failed request in timeout mode waited the full 2 s and got nothing, which is what the 'seconds wasted' column adds up)\n")
        L.append("| Configuration | Failed requests | Extra cost vs no outage | `default`-class latency of the requests that were served, p50 / p95 / max (s) | Seconds wasted on dead calls | Calls skipped by the open breaker |\n|---|---:|---:|---|---:|---:|")
        for name, m in out[mode].items():
            L.append(f"| {name} | {m.failed} ({m.failed / n:.1%}) | ${m.cost_usd - ref.cost_usd:+.4f} | {m.lat_p50:.2f} / {m.lat_p95:.2f} / {m.lat_max:.2f} | {m.wasted_s:.0f} | {m.breaker_skips} |")
        L.append("")
    L.append("Reading it: a plain proxy fails every `default` request in the window (and in timeout mode makes each wait the full 2 s first). Fallback turns those failures into answers from `standard` "
             "and the price is that provider's tokens plus, in timeout mode, 2 s of waiting on every request. The breaker removes the waiting after 3 failed calls and lets one probe through per 30 s. "
             "**The breaker has a price too:** after the provider recovers it stays open for up to its cooldown, so some requests keep going to the more expensive `standard` for a while; "
             "that is why its extra cost is slightly higher than fallback alone. The extra cost is small in absolute terms because `standard` is only 10x the cheap provider's price, the outage is short, "
             "and the requests that fall back are the short `default` ones. Failures cost nothing in this simulation (a negative extra cost just means nothing was served).\n")
    L.append("## 4. Spending cap under a burst\n")
    L.append(f"{burst['concurrent']} requests arrive at the same instant for a team capped at ${burst['cap_usd']}. Each takes 10 ms in the provider.\n")
    L.append("| Approach | Requests admitted | Money spent (USD) | Cap respected |\n|---|---:|---:|---|")
    L.append(f"| check `spent < cap`, call, add the cost afterwards | {burst['naive_admitted']} | {burst['naive_spent_usd']:.4f} | {'yes' if burst['naive_spent_usd'] <= burst['cap_usd'] else 'NO'} |")
    L.append(f"| reserve the worst case first, settle after (this gateway) | {burst['reserve_admitted']} | {burst['reserve_spent_usd']:.6f} | {'yes' if burst['reserve_spent_usd'] <= burst['cap_usd'] else 'NO'} |\n")
    L.append(f"The reservation is conservative: it holds the worst case (`max_tokens` of output at the provider's price), so only {burst['reserve_admitted']} requests were admitted and the real spend "
             f"was {burst['reserve_spent_usd'] / burst['cap_usd']:.0%} of the cap. A cap is never exceeded, at the cost of leaving some headroom unused when many calls are in flight.\n")
    L.append("## What this report does not show\n")
    L.append("* A real model: no provider here is real, so quality, real latency distributions, rate limits and real prices are absent.\n"
             "* Real traffic: the repetition rate of real prompts (the Zipf shape, the 25% variants) decides the cache result; yours will differ, in either direction.\n"
             "* Token counts are estimated (about 4 characters per token) for the spending reserve; the simulated provider reports its own counts. A real provider's tokeniser will differ.\n"
             "* One run per cell, seeded: the numbers repeat exactly, but that is repeatability, not a confidence interval.\n"
             "* Streaming responses, tool calls and multimodal inputs are not handled by the gateway and not simulated.\n")
    return "\n".join(L), R
