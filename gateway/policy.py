"""The policy file: providers, prices, routes, cache, breaker, teams and keys. Parsed strictly: an unknown field or a
route that points at a provider that does not exist is an error at load time, not a surprise at 3 a.m."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

NANO = 1_000_000_000          # money is kept in integer nano-USD: no float drift in a spend cap


class PolicyError(ValueError):
    pass


def hash_key(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def usd_to_nano(usd: float) -> int:
    return int(round(float(usd) * NANO))


def _only(d: dict, allowed: set[str], where: str) -> dict:
    if not isinstance(d, dict):
        raise PolicyError(f"{where} must be a mapping")
    extra = set(d) - allowed
    if extra:
        raise PolicyError(f"{where}: unknown field(s) {sorted(extra)}")
    return d


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    kind: str                        # "sim" | "openai"
    in_nano_per_token: int           # nano-USD per input token  (USD per million tokens x 1000)
    out_nano_per_token: int
    latency_s: float = 0.5
    base_url: str = ""
    model: str = ""
    api_key_env: str = ""            # NAME of the environment variable; the secret itself is never in the policy


@dataclass(frozen=True)
class CacheSpec:
    enabled: bool = True
    ttl_s: float = 900
    max_entries_per_team: int = 2000
    normalize: bool = True
    max_temperature: float = 0.3


@dataclass(frozen=True)
class BreakerSpec:
    enabled: bool = True
    failure_threshold: int = 3
    cooldown_s: float = 30


@dataclass(frozen=True)
class KeySpec:
    id: str
    team: str
    sha256: str
    routes: tuple[str, ...]
    daily_cap_nano: int | None = None


@dataclass(frozen=True)
class Policy:
    providers: dict[str, ProviderSpec]
    routes: dict[str, tuple[str, ...]]
    keys: dict[str, KeySpec]                       # sha256 -> key
    team_caps_nano: dict[str, int]
    cache: CacheSpec = CacheSpec()
    breaker: BreakerSpec = BreakerSpec()
    fallback: bool = True
    default_route: str = "default"
    default_max_tokens: int = 256
    max_max_tokens: int = 2048
    default_temperature: float = 0.0
    max_input_chars: int = 20_000
    provider_timeout_s: float = 2.0
    budget_window_s: float = 86_400
    audit_path: str = ""


def parse_policy(raw: dict) -> Policy:
    raw = _only(raw, {"version", "defaults", "providers", "routes", "cache", "breaker", "routing", "teams", "keys", "audit"}, "policy")
    if raw.get("version") != 1:
        raise PolicyError("policy: version must be 1")
    d = _only(raw.get("defaults", {}), {"route", "max_tokens", "max_max_tokens", "temperature", "max_input_chars",
                                         "provider_timeout_s", "budget_window_s"}, "defaults")
    providers: dict[str, ProviderSpec] = {}
    for name, p in (raw.get("providers") or {}).items():
        p = _only(p, {"kind", "input_usd_per_mtok", "output_usd_per_mtok", "latency_s", "base_url", "model", "api_key_env"},
                  f"providers.{name}")
        if p.get("kind") not in ("sim", "openai"):
            raise PolicyError(f"providers.{name}: kind must be 'sim' or 'openai'")
        for f in ("input_usd_per_mtok", "output_usd_per_mtok"):
            if not isinstance(p.get(f), (int, float)) or p[f] < 0:
                raise PolicyError(f"providers.{name}.{f} must be a non-negative number")
        if p["kind"] == "openai" and not (p.get("base_url") and p.get("model") and p.get("api_key_env")):
            raise PolicyError(f"providers.{name}: an 'openai' provider needs base_url, model and api_key_env")
        providers[name] = ProviderSpec(name, p["kind"], int(round(p["input_usd_per_mtok"] * 1000)),
                                       int(round(p["output_usd_per_mtok"] * 1000)), float(p.get("latency_s", 0.5)),
                                       p.get("base_url", ""), p.get("model", ""), p.get("api_key_env", ""))
    if not providers:
        raise PolicyError("policy: at least one provider is required")
    routes: dict[str, tuple[str, ...]] = {}
    for name, order in (raw.get("routes") or {}).items():
        if not isinstance(order, list) or not order:
            raise PolicyError(f"routes.{name} must be a non-empty list")
        for p in order:
            if p not in providers:
                raise PolicyError(f"routes.{name}: unknown provider '{p}'")
        if len(set(order)) != len(order):
            raise PolicyError(f"routes.{name}: a provider appears twice")
        routes[name] = tuple(order)
    default_route = d.get("route", "default")
    if default_route not in routes:
        raise PolicyError(f"defaults.route '{default_route}' is not a route")
    c = _only(raw.get("cache", {}), {"enabled", "ttl_s", "max_entries_per_team", "normalize", "max_temperature"}, "cache")
    b = _only(raw.get("breaker", {}), {"enabled", "failure_threshold", "cooldown_s"}, "breaker")
    r = _only(raw.get("routing", {}), {"fallback"}, "routing")
    teams: dict[str, int] = {}
    for name, t in (raw.get("teams") or {}).items():
        t = _only(t, {"daily_cap_usd"}, f"teams.{name}")
        if not isinstance(t.get("daily_cap_usd"), (int, float)) or t["daily_cap_usd"] < 0:
            raise PolicyError(f"teams.{name}.daily_cap_usd must be a non-negative number")
        teams[name] = usd_to_nano(t["daily_cap_usd"])
    keys: dict[str, KeySpec] = {}
    seen_ids: set[str] = set()
    for k in raw.get("keys") or []:
        k = _only(k, {"id", "team", "sha256", "routes", "daily_cap_usd"}, "keys[]")
        if k.get("team") not in teams:
            raise PolicyError(f"keys[{k.get('id')}]: team '{k.get('team')}' has no cap in 'teams'")
        if not re.fullmatch(r"[0-9a-f]{64}", str(k.get("sha256", ""))):
            raise PolicyError(f"keys[{k.get('id')}]: sha256 must be 64 hex characters (the hash of the secret, never the secret)")
        if k["id"] in seen_ids or k["sha256"] in keys:
            raise PolicyError(f"keys[{k['id']}]: duplicate id or secret")
        allowed = tuple(k.get("routes") or [default_route])
        for ro in allowed:
            if ro not in routes:
                raise PolicyError(f"keys[{k['id']}]: unknown route '{ro}'")
        cap = k.get("daily_cap_usd")
        if cap is not None and (not isinstance(cap, (int, float)) or cap < 0):
            raise PolicyError(f"keys[{k['id']}].daily_cap_usd must be a non-negative number")
        seen_ids.add(k["id"])
        keys[k["sha256"]] = KeySpec(k["id"], k["team"], k["sha256"], allowed, None if cap is None else usd_to_nano(cap))
    spec = Policy(
        providers=providers, routes=routes, keys=keys, team_caps_nano=teams,
        cache=CacheSpec(bool(c.get("enabled", True)), float(c.get("ttl_s", 900)), int(c.get("max_entries_per_team", 2000)),
                        bool(c.get("normalize", True)), float(c.get("max_temperature", 0.3))),
        breaker=BreakerSpec(bool(b.get("enabled", True)), int(b.get("failure_threshold", 3)), float(b.get("cooldown_s", 30))),
        fallback=bool(r.get("fallback", True)), default_route=default_route,
        default_max_tokens=int(d.get("max_tokens", 256)), max_max_tokens=int(d.get("max_max_tokens", 2048)),
        default_temperature=float(d.get("temperature", 0.0)), max_input_chars=int(d.get("max_input_chars", 20_000)),
        provider_timeout_s=float(d.get("provider_timeout_s", 2.0)), budget_window_s=float(d.get("budget_window_s", 86_400)),
        audit_path=str((raw.get("audit") or {}).get("path", "")))
    if spec.breaker.failure_threshold < 1 or spec.provider_timeout_s <= 0 or spec.budget_window_s <= 0:
        raise PolicyError("breaker.failure_threshold, provider_timeout_s and budget_window_s must be positive")
    return spec


def load_policy(path: str | Path) -> Policy:
    with open(path, encoding="utf-8") as f:
        return parse_policy(yaml.safe_load(f))
