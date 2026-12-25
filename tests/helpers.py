import copy
import pathlib

import yaml

from gateway.audit import AuditLog
from gateway.clock import VirtualClock
from gateway.core import Gateway
from gateway.factory import build_providers
from gateway.policy import parse_policy

ROOT = pathlib.Path(__file__).resolve().parent.parent
BASE = yaml.safe_load((ROOT / "config" / "policy.yaml").read_text(encoding="utf-8"))
ALPHA, ALPHA_BATCH, BETA, GAMMA = "demo-alpha", "demo-alpha-batch", "demo-beta", "demo-gamma"


def make_policy(edit=None):
    d = copy.deepcopy(BASE)
    if edit:
        edit(d)
    return parse_policy(d)


def make_gateway(edit=None, sim=None, real_delay_s=0.0):
    pol = make_policy(edit)
    clock = VirtualClock()
    kw = {n: dict(real_delay_s=real_delay_s, **(sim or {}).get(n, {})) for n in pol.providers}
    provs = build_providers(pol, clock, sim_kwargs=kw)
    gw = Gateway(pol, provs, clock=clock, audit=AuditLog(), secret=b"k" * 32)
    return gw, provs, clock


def body(text="What is the capital of Chile?", **kw):
    return {"messages": [{"role": "user", "content": text}], **kw}
