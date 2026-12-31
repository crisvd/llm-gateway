# Questions a platform, security or finance team would ask

**What stops one team from spending everyone's budget?** Each team has a daily cap and each key can have a smaller one inside it. The cap is enforced by reserving the worst-case cost before the call, not by checking afterwards; a test fires 50 simultaneous requests and a simulation 200 at a cap that fits about 10, and the cap holds (the naive check admitted all 200 and spent 13.5x the cap). The price is conservatism: about a third of the cap stayed unused in the burst. Spend is in memory, so a restart resets the day's counters and several replicas would each enforce their own cap. For real use the counters need a shared store.

**Can team B see team A's data through the cache?** No: the lookup is `(team, key)`, the team is inside the key, and the identity comes only from the API key, never from a header or body field (a test sends forged ones). Measured cost of that isolation in the simulation: hits lost on 8.2% of requests. Two keys of the same team do share entries.

**Where does personal data go?** A RUT, e-mail address or Chilean phone number in a prompt is replaced by a placeholder before the cache and before any provider sees it; the provider's answer gets the caller's own values put back. The audit log holds counts by kind and no content at all. Limits: pattern matching misses a RUT written without a dash, an e-mail written "(at)/(dot)", names and addresses, and it can mask a code that looks like a phone number; and masking changes the question (a provider cannot validate `[RUT_1]`). It does not scan what the provider returns. This is a mitigation, not a compliance claim.

**What do you log?** One line per request: request id, time, key id, team, route, each provider attempt and its outcome, cache result, token counts, cost in nano-USD, PII counts by kind, latency. Never the prompt, the answer, a secret or a masked value; a failed login is logged without the secret that was tried. Lines are hash-chained so an edit or deletion is detectable by anyone who does not control the whole file.

**What happens when a provider is down?** The request falls back to the next provider on the route (only for errors another provider might not have: timeouts, network errors, 429, 5xx). A circuit breaker stops sending traffic to a provider after 3 consecutive failures and probes it once per 30 s. In the simulation a 20% outage failed 14.0% of requests on a plain proxy and 0% with fallback; the breaker brought the p95 of served requests from 2.85 s to 0.85 s. The breaker keeps traffic on the more expensive fallback for up to its cooldown after recovery.

**What does it cost to run, and what does it save?** It is a Python service whose run-time dependencies are FastAPI, uvicorn, httpx and PyYAML. Its own overhead is about 0.07-0.09 ms per request in-process (the HTTP layer was not measured). The savings in the report (40.6% from routing, 73% from the cache, 84% together) come from a synthetic workload with illustrative prices and assume the cheaper provider's answers are acceptable. **Treat them as an illustration of the mechanism, not a forecast of your bill.**

**Does cheaper routing hurt quality?** I do not know: nothing here measures answer quality, and the saving is conditional on it. Before routing real traffic to a cheaper model, evaluate that model on your own tasks (see `evals-bakeoff` in this portfolio for how I would do that).

**Can I plug in a real provider?** There is an OpenAI-compatible adapter (`kind: openai`) with the key read from an environment variable. It has only been tested against a fake HTTP transport: I never sent a real request. Which errors trigger a fallback is decided there and tested for 429, 5xx, 4xx, timeouts, network errors and malformed answers.

**Streaming? Tool calls? Images?** Not supported; `stream: true` returns 400. This is the first gap to close for a real deployment.

**How are keys managed?** The policy stores only SHA-256 hashes of the secrets and refuses anything that is not a hash. Rotation means adding a new hash and removing the old one and restarting; there is no rotation tooling, no per-key rate limit and no expiry. A stolen key can spend up to its cap until it is removed.

**Is it production-ready?** No, and the README says why: in-memory state (spend resets on restart, caps multiply with replicas), no streaming, no TLS or rate limiting, a simulator in place of any measured provider, and PII masking by patterns. It is a tested reference for how the pieces should behave.

**What would you do next?** A shared store with atomic reserve/settle for budgets and the cache; streaming with settle-at-end; per-key rate limits; an anchor for the audit chain; evaluating routed answers against a quality set; and a proper entity recogniser for PII behind the same masking interface.
