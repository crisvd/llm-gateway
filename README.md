# llm-gateway

**A policy-driven proxy in front of LLM providers: routing with fallback, a per-team cache, spending caps that hold under concurrency, PII masking before anything leaves, and an audit trail with no content in it — with the savings measured, and the limits of that measurement written next to it.**

> Spanish summary: [README.es.md](README.es.md). Savings report: [reports/savings.md](reports/savings.md). Decisions: [docs/DECISIONS.md](docs/DECISIONS.md). Risks: [docs/risk-matrix.md](docs/risk-matrix.md).

Everything runs offline and costs nothing: the default providers are deterministic simulators (latency, failures and prices are injectable) and the one real-protocol adapter is tested only against a fake HTTP transport. **No real model was called, so nothing here says anything about answer quality.**

## The request path

```text
client ── POST /v1/chat/completions (OpenAI-compatible) ──►
  1 authenticate     Bearer key -> SHA-256 -> team + allowed routes (identity comes ONLY from the key; X-Team headers are ignored)
  2 validate         shape, max_tokens, temperature, input size; stream=true is refused
  3 mask PII         RUT, e-mail, Chilean phone -> [RUT_1] ...   (before the cache and before any provider)
  4 cache            per-team namespace; key = HMAC(team, route, params, masked prompt, keyed hash of the PII values)
  5 route            policy order, e.g. small -> standard -> premium
      for each provider: breaker open? skip   |   reserve worst-case cost on key+team cap? else skip   |   call (timeout)
         failure (retryable)  -> release the reservation, record it, next provider
         success              -> settle the real cost, close the breaker, store in cache
  6 restore          the caller's own PII values are put back into the answer
  7 audit            one hash-chained JSON line: who, route, each attempt, cache, tokens, cost, PII counts. Never content.
```

## What was measured (synthetic workload, seed 7, 6,000 requests — all assumptions in [reports/savings.md](reports/savings.md))

| Question | Result |
|---|---|
| Routing: cheap provider first for short tasks, premium first for reasoning, vs every request to premium | **40.6% cheaper** ($13.20 vs $22.23) — *assuming the cheap provider's answers are acceptable, which was not tested* |
| Cache, normalised text, one namespace per team | 73.3% hit rate, 73.3% cheaper than no cache. Workload has only 400 distinct prompts, so this is high **by construction** |
| What isolating the cache per team costs | A cache shared across teams would have had 491 more hits (8.2% of requests) and saved $1.25 more — and would have served one team's answers to another. Not taken |
| What PII masking costs the cache | Requests containing a RUT hit the cache 1.5% of the time vs 81.5% for the rest: a different RUT is a different entry on purpose |
| Routing + cache together | 84.1% cheaper than always-premium, under all the assumptions above |
| The cheap provider is down for 20% of the run | A plain proxy fails 14.0% of requests. With fallback 0% fail; with the breaker the 2 s timeout stops being paid on every request (p95 of served `default` requests 2.85 s -> 0.85 s). Fallback costs $0.26 extra; the breaker costs a little more after recovery (it stays open up to its cooldown) |
| 200 simultaneous requests vs a $0.0004 cap | Check-then-add admitted all 200 and spent $0.0054 (13.5x the cap). Reserve-then-settle admitted 9 and spent $0.00026. The cost: 36% of the cap was held back as headroom |
| The gateway's own cost | ~0.07–0.09 ms median per request in-process with the simulated provider (HTTP/ASGI layer not measured) |

101 tests (policy parsing, PII, budget races, breaker, cache isolation, fallback, adapter errors, audit chain, HTTP, simulation).

## Bugs the tests and the simulation found in my own work

* `ORD-20261225` was being masked as a landline phone. A hyphen glued to the front of a digit group now means "identifier", with the trade-off that `fono-912345678` is missed (pinned in a test).
* My first "shared cache" measurement showed 0 extra hits: I had changed the hash but not the namespace lookup, so it measured nothing. Fixed before any number was published.
* My first outage table reported p95 over all requests, which `reasoning` traffic dominates, so the outage barely showed. It now reports the affected class, successful requests only, and says so.
* One test of mine used a cap that premium's worst case fit under, so the test failed for the wrong reason; fixed the arithmetic, not the code.

## What this does NOT do (read before trusting it)

* **No real model, no quality measurement.** Routing savings are conditional on quality I did not test. Prices are illustrative, not a vendor's.
* **State is in memory.** Spend, cache and breakers live in one process: a restart resets today's spend, and N replicas each enforce their own cap (the effective cap is N times larger). A shared store is the missing piece for any real deployment.
* **PII masking is pattern matching.** It misses a RUT without a dash, an e-mail written "(at)/(dot)", names and addresses, and it can mask an order code that looks like a phone number. All pinned in tests. It does not inspect what the provider *returns* beyond restoring placeholders.
* **Masking changes the question.** A provider asked "is [RUT_1] valid?" cannot answer.
* **No streaming** (`stream: true` is refused), tool calls or multimodal input.
* **No rate limiting per key, no key rotation tooling, no admin API.** A stolen key can spend up to its cap.
* **The audit chain is tamper-evident, not tamper-proof:** anyone who can rewrite the whole file can rewrite the whole chain, and lines cut off the end leave no trace; it needs an external anchor (a copy of the latest hash) to be evidence.
* **Token counts are estimated** (~4 characters per token) for the spending reserve.
* **One run per experiment cell**, seeded: repeatable, not a confidence interval.
* **Not hardened for the open internet:** it binds to 127.0.0.1 and has no TLS; put it behind your own ingress.

## Run it

```bash
python -m venv .venv && source .venv/bin/activate              # Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt
python -m unittest discover -s tests -t .        # 101 tests, ~4 s
python -m gateway check-policy                    # parse and summarise config/policy.yaml
python -m gateway serve --port 8088               # 127.0.0.1 only
python -m gateway report                          # regenerates reports/savings.md (~6 s)
python -m gateway hash-key                        # prompts for a secret; prints the SHA-256 for the policy
```

```bash
curl -s http://127.0.0.1:8088/v1/chat/completions -H "Authorization: Bearer demo-alpha" -H "Content-Type: application/json" \
  -d '{"model":"default","messages":[{"role":"user","content":"Cliente 12.345.678-5 pide una nota de credito"}],"max_tokens":64}'
```

Demo secrets (the policy stores only their hashes): `demo-alpha`, `demo-alpha-batch`, `demo-beta`, `demo-gamma`. Replace them before any real use.

## Layout

```
gateway/core.py        the request path above
gateway/policy.py      strict YAML policy (an unknown field or a dangling route is a load-time error)
gateway/pii.py         masking and restoring
gateway/budget.py      reserve -> settle caps, integer nano-USD, windowed
gateway/cache.py       per-team namespaces, HMAC keys
gateway/breaker.py     closed / open / half-open with a single probe
gateway/providers.py   SimProvider (deterministic) and OpenAICompatProvider (injectable transport)
gateway/audit.py       hash-chained JSONL, no content
gateway/app.py         FastAPI: /v1/chat/completions, /v1/usage, /healthz
gateway/sim.py         seeded workload + the experiments behind the report
config/policy.yaml     example policy      docs/  decisions, configuration, enterprise Q&A, risk matrix
```

Part of a portfolio: see [`privacy-toolkit-chile`](https://github.com/crisvd/privacy-toolkit-chile) for a fuller PII approach, [`governance-as-code`](https://github.com/crisvd/governance-as-code) for policy-as-code ideas, and [`llm-observability`](https://github.com/crisvd/llm-observability) for tracing what a gateway like this forwards.
