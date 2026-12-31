# Decisions

Each entry says what was chosen, why, and what it costs.

## 1. Build the gateway instead of depending on an existing one (LiteLLM, Portkey, a cloud API gateway...)

**Chosen:** a small purpose-built service. **Why:** the point of this repository is to show the *mechanisms* (a reserve-then-settle cap, a per-team cache, masking before caching, a breaker) and to test them against attacks. Using a ready-made proxy would show that I can configure one.

**What an established gateway would give you, and I do not have:** a large catalogue of provider adapters, streaming, tool-call and multimodal pass-through, a shared store for budgets and cache (so caps survive restarts and replicas), key-management and admin interfaces, rate limiting, and a community that finds bugs. **What it would cost you:** a dependency with a large surface (a supply-chain and upgrade burden), features you do not need, and policy you have to verify rather than read. I did not evaluate any of them for this repository, so I make no claim about how any specific product behaves.

**How to use this repo if you adopt one:** as a checklist. Ask of any gateway: is the cache namespaced by tenant? Is the cap enforced by reservation or by checking afterwards? Is PII masked before the cache key is computed and before logging? Does a failed login log the secret that was tried? Each has a test here that you can port.

## 2. Spending caps: reserve the worst case, settle the real cost

Checking `spent < cap` and adding the cost after the call is a race: concurrent requests all see the same `spent` (measured: 200 admitted, 13.5x the cap). The gateway reserves `input_estimate x price_in + max_tokens x price_out` on every scope (key and team) atomically before calling, then replaces it with the real cost, or releases it on failure. **Cost:** the reservation is conservative, so under concurrency some of the cap is held back (36% unused in the burst test). A cap is a guarantee, not a target.

## 3. Money is integer nano-USD

No float drift in a cap. $1 per million tokens is 1,000 nano-USD per token, so every price in the policy converts exactly. A window rollover resets spend; a reservation that settles after the window rolled is ignored (the spend belongs to a window that no longer counts, a small under-count at the boundary).

## 4. Cache: one namespace per team, key includes the PII values (keyed)

A shared cache serves team B the answer team A paid for, possibly with A's context in it. Measured cost of refusing that: 8.2% of requests fewer hits in the simulation. The lookup is `(team, key)` and the team is also inside the key, so neither a hash collision nor a bug in one place crosses teams; each team also has its own size limit so one cannot evict another. The unit of isolation is the **team**: two keys of the same team share entries (documented, tested).

The key also contains an HMAC of the masked values, with a per-process random secret. Two prompts that differ only in the RUT inside them must not share an answer (the answer can depend on it), and the key must not let anyone recover the RUT, hence a keyed hash and not the value or a plain hash (a RUT has too little entropy to hide behind SHA-256). The cache stores the masked text; it holds no PII.

## 5. Mask before the cache and before any provider; log no content at all

Masking after a cache lookup would put PII in cache keys and values; masking after the provider call is too late. The audit trail records counts by kind (`{"RUT": 1}`), never values and never the prompt or the answer: the safest PII in a log is the PII that is not there. **Cost:** you cannot replay or debug a conversation from the audit log; that needs a separate, access-controlled store with its own retention rules. Placeholders in the provider's answer are replaced by *this request's* values only.

## 6. Identity comes only from the API key

Teams, allowed routes and caps hang off the key's SHA-256. Headers (`X-Team`) and body fields (`team`, `user`) are ignored; a test pins this at the HTTP layer. The policy file holds hashes, never secrets, and refuses a value that is not 64 hex characters. A failed login is audited without the secret that was tried.

## 7. The breaker: consecutive failures, a single probe

Open after N consecutive failures; after the cooldown let exactly one request through (half-open); success closes, failure re-opens at once. **Why:** without it every request during an outage pays the full timeout before falling back (p95 2.85 s vs 0.85 s in the simulation). **Cost, measured and stated in the report:** after recovery the breaker stays open for up to its cooldown, so some requests keep going to the more expensive provider.

## 8. Fall back only on errors another provider might not have

Timeouts, network errors, 429 and 5xx are retryable; other 4xx are not (the request itself is wrong, the next provider would reject it too, and retrying would multiply the cost of a bad request). The gateway also treats an exception inside a provider and a malformed answer as a failed attempt, and puts a hard cap above the provider's own timeout.

## 9. Providers are simulators by default; the real adapter is tested with a fake transport

Zero cost and fully deterministic: latency, failures and prices are injectable, and a virtual clock drives the breaker, the cache TTL and the spend window, so no test sleeps. The OpenAI-compatible adapter is exercised only through `httpx.MockTransport`; I never sent a request anywhere. Its API key comes from an environment variable named in the policy; a missing variable stops start-up instead of silently degrading.

## 10. The cache only serves requests that are cheap to repeat

Temperature at or below `cache.max_temperature` (default 0.3), with a missing temperature treated as the gateway default (0). `Cache-Control: no-cache` bypasses it. Failures are never cached. Normalisation (case, spacing, trailing punctuation) is on by default and adds hits (618 in the simulation) at the cost of treating "Capital of Chile" and "capital of chile?" as the same question; turn it off for tasks where that matters.

## 11. Audit: hash-chained, not signed

Each line carries the SHA-256 of the previous one, so an edited, deleted or reordered line is detected as long as another line follows it (tested). Cutting lines off the end is **not** detected (a test documents it). A restart continues the chain of the existing file. It is tamper-**evident** only for someone who cannot rewrite the whole file; for evidence you must anchor the latest hash somewhere the writer cannot reach.

## 12. The phone pattern ignores a number glued to a hyphen

`ORD-20261225` is an order code, not a landline; the cost is that `fono-912345678` is not masked. Both are pinned in tests, together with the known misses (a RUT without a dash, obfuscated e-mails, names, addresses). Pattern matching has a ceiling; a named-entity model would raise it and is out of scope.

## 13. State is in memory (the deliberate limit)

Budgets, cache and breaker state live in the process. It keeps the code small enough to read and test, and it is the main reason this is not production-ready: a restart resets today's spend and N replicas enforce N independent caps. The fix is a shared store with atomic reserve/settle (Redis scripts or a database row lock), and the reservation logic here is written so only `Budget` has to change.

## 14. Token counts are estimated

About 4 characters per token, plus 3 per message. A cap needs a conservative number, not a tokenizer; the provider's reported usage replaces the estimate at settlement. An estimate that is too low lets a request start that a real tokenizer would have refused; the worst case still uses `max_tokens`, which bounds the output side.

## 15. No streaming

`stream: true` is a 400. Streaming breaks "settle after the call" (cost is only known at the end), and complicates restoring placeholders split across chunks. It is the first thing a real deployment would need and the one I chose not to fake.
