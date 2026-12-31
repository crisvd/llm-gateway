# Risk matrix

Likelihood (L) and impact (I) are my judgement, 1-5, for running this design as it is. "Status" says what the repository does about the risk.

| ID | Risk | L | I | What the repository does | Status |
|---|---|---|---|---|---|
| R1 | **Spend counters live in memory**: a restart resets today's spend; N replicas enforce N caps | 5 | 4 | Documented in README and decisions; only `Budget` has to change for a shared store | **Open** (known limit) |
| R2 | **A concurrent burst overshoots a cap** | 3 | 4 | Reserve-then-settle; tested with 300 threads and 50 concurrent requests; measured against the naive version | Mitigated |
| R3 | **One team receives another team's cached answer** | 2 | 5 | Per-team namespace, team inside the key, identity only from the key; header/body spoofing and poisoning tests | Mitigated; keys of one team share entries by design |
| R4 | **PII reaches a provider, the cache or the log** because the pattern did not match | 4 | 4 | Masked before cache and provider; no content in the log; tests for formats, system messages, error paths and the cache contents | **Partly mitigated**: patterns miss RUT without dash, obfuscated e-mail, names, addresses |
| R5 | **Masking breaks the task** (a provider cannot validate `[RUT_1]`) | 4 | 2 | Stated; cache key includes the values so answers are not reused across different values | Accepted |
| R6 | **Over-masking** (an order code that looks like a phone) | 3 | 2 | One pattern tightened (`ORD-...`); the residual false positive is pinned in a test | Accepted |
| R7 | **A stolen API key spends up to its cap** | 3 | 3 | Per-key and per-team caps; hashes only in the policy; failed logins audited without the secret | **Open**: no rotation tooling, no per-key rate limit, no expiry |
| R8 | **Cheaper routing lowers answer quality** unnoticed | 4 | 4 | Stated everywhere that savings assume acceptable quality; nothing measures it | **Open** |
| R9 | **Cache serves a stale or wrong answer** (TTL too long, normalisation merging different questions) | 3 | 3 | TTL, `normalize` flag, temperature gate, `no-cache` header, failures never cached | Mitigated by configuration |
| R10 | **Breaker hides a recovered provider** (traffic stays on the expensive fallback for a cooldown) | 3 | 2 | Measured and stated in the report; `cooldown_s` is configurable | Accepted |
| R11 | **Fallback multiplies the cost of a bad request** | 2 | 3 | Only retryable errors fall back; a 4xx from a provider stops the request | Mitigated |
| R12 | **Audit log tampering** | 2 | 3 | Hash chain detects edits, deletions and reordering of any line that has a successor | **Partly**: cutting lines off the end is not detected, and whoever can rewrite the whole file can rewrite the chain; needs an external anchor |
| R13 | **Token estimate too low** lets a request start that a real tokenizer would refuse | 3 | 2 | Worst case uses `max_tokens`; settlement uses the provider's reported usage | Accepted |
| R14 | **Denial of service**: no per-key rate limit, in-process state | 3 | 3 | Input-size and `max_tokens` limits only | **Open** |
| R15 | **Provider key leaks** (logs, errors, policy) | 2 | 5 | Key only from an environment variable named in the policy; test that it appears nowhere in audit, body or headers; start-up error names the variable, not a value | Mitigated |
| R16 | **A hung provider ties up requests** | 3 | 3 | Per-provider timeout plus a hard cap above it; breaker | Mitigated |
| R17 | **The simulation is mistaken for evidence of savings** | 4 | 3 | Report and README say synthetic, illustrative prices, quality unmeasured, one seeded run | Documented |
| R18 | **No streaming** pushes users to a client that bypasses the gateway | 3 | 3 | `stream: true` is refused explicitly | Open (gap) |
| R19 | **Open to the network without TLS** | 2 | 5 | Binds to 127.0.0.1; documented | Accepted for a reference build; needs an ingress |
| R20 | **Prompt injection** through a prompt that tells the provider to ignore the policy | 3 | 3 | Not addressed: the gateway enforces who may call what and how much, not what a prompt asks | **Out of scope** (see `agente-navegacion-web` and the red-teaming work in the portfolio) |

**Launch conditions for real use:** R1 (shared store), R7 (key rotation and rate limits), R8 (a quality evaluation of the routed models), R14, R18, and an external anchor for the audit chain.
