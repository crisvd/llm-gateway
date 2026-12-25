"""Build provider objects from the policy. `sim` providers need nothing; `openai` providers read their key from the
environment variable the policy names, and refuse to start without it (a missing key must not become a silent fallback)."""
from __future__ import annotations

import os

from .policy import Policy
from .providers import OpenAICompatProvider, SimProvider


def build_providers(policy: Policy, clock, env=None, transport=None, sim_kwargs: dict | None = None) -> dict:
    env = os.environ if env is None else env
    out = {}
    for name, spec in policy.providers.items():
        if spec.kind == "sim":
            out[name] = SimProvider(spec, clock, timeout_s=policy.provider_timeout_s, **(sim_kwargs or {}).get(name, {}))
        else:
            key = env.get(spec.api_key_env)
            if not key:
                raise RuntimeError(f"provider '{name}' needs the environment variable {spec.api_key_env}")
            out[name] = OpenAICompatProvider(spec, key, transport)
    return out
