# Configuration

Everything is in one YAML file, parsed strictly (`python -m gateway check-policy`): an unknown field, a route pointing at a missing provider, a negative cap or a key that is not a 64-hex hash is an error at load time. Prices are in USD per million tokens and are illustrative in the example file.

| Setting | Default | What it does and what is safe to change |
|---|---|---|
| `defaults.route` | `default` | Route used when the request has no `model`. Must exist |
| `defaults.max_tokens` / `max_max_tokens` | 256 / 2048 | Output limit when the caller sends none / the most a caller may ask for. **The reservation uses `max_tokens`**, so a high default holds back more of the cap |
| `defaults.temperature` | 0.0 | Assumed when the caller sends none. Only requests at or below `cache.max_temperature` are cached |
| `defaults.max_input_chars` | 20000 | Larger inputs get a 413 before anything else happens |
| `defaults.provider_timeout_s` | 2.0 | Per-provider timeout. A hard stop 1 s above it catches a provider that ignores its own |
| `defaults.budget_window_s` | 86400 | Length of the spending window (a fixed window aligned to the clock, not rolling) |
| `providers.<name>.kind` | - | `sim` (deterministic, offline) or `openai` (OpenAI-compatible HTTP; needs `base_url`, `model`, `api_key_env`) |
| `providers.<name>.input_usd_per_mtok` / `output_usd_per_mtok` | - | Prices used for the reservation and the settlement |
| `providers.<name>.latency_s` | 0.5 | `sim` only: base latency |
| `providers.<name>.api_key_env` | - | NAME of an environment variable holding the provider key. The key is never in the policy; start-up fails if it is unset |
| `routes.<name>` | - | Ordered provider list. First is tried first; the rest are fallbacks. A provider may appear once per route |
| `routing.fallback` | true | `false` tries only the first provider of the route (a plain proxy). Used by the simulation to measure what fallback buys |
| `cache.enabled` | true | Turning it off removes every saving in section 2 of the report |
| `cache.ttl_s` | 900 | Entries older than this are misses. Raise it for stable answers, lower it when the model or the data behind the answer changes |
| `cache.max_entries_per_team` | 2000 | LRU size **per team**: one team cannot evict another's entries |
| `cache.normalize` | true | Case, spacing and trailing punctuation are ignored when matching. Set `false` where a small difference changes the meaning |
| `cache.max_temperature` | 0.3 | Requests warmer than this are never cached |
| `breaker.enabled` / `failure_threshold` / `cooldown_s` | true / 3 / 30 | Open after N consecutive failures; after the cooldown one probe is allowed. A long cooldown keeps traffic on the fallback longer after a provider recovers |
| `teams.<name>.daily_cap_usd` | - | Cap for the team across all its keys. Required for every team that has a key |
| `keys[].id` | - | Name used in logs and usage (never the secret) |
| `keys[].team` | - | The team this key belongs to |
| `keys[].sha256` | - | SHA-256 of the secret (`python -m gateway hash-key`). **Never put the secret in the file** |
| `keys[].routes` | `[defaults.route]` | Routes this key may use; anything else is a 403 |
| `keys[].daily_cap_usd` | none | Optional cap for this key *inside* the team cap |
| `audit.path` | `""` | JSONL file for the audit trail; empty keeps it in memory only (bounded) |

**Demo secrets** in the example policy: `demo-alpha`, `demo-alpha-batch`, `demo-beta`, `demo-gamma`. They are public in this repository; replace them.

**Service:** `python -m gateway serve --policy FILE --port N` binds to `127.0.0.1` only. There is no TLS and no rate limiting; put it behind your own ingress.

## Response headers

`X-Request-Id` (also on errors; the audit line has the same id), `X-Gateway-Cache` (`hit`, `miss` or `bypass`), `X-Gateway-Provider`, `X-Gateway-Cost-Usd`.

## Status codes

400 invalid request or unknown route · 401 missing or unknown key · 403 route not allowed for this key · 413 input too long · 429 spending cap reached · 502 no provider on the route could serve it.
