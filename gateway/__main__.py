"""CLI:  python -m gateway serve | hash-key | check-policy | report"""
from __future__ import annotations

import argparse
import getpass
import json
import sys
from pathlib import Path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="gateway")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the HTTP service on 127.0.0.1")
    s.add_argument("--policy", default="config/policy.yaml")
    s.add_argument("--port", type=int, default=8088)
    h = sub.add_parser("hash-key", help="read a secret from the terminal (not argv, so it stays out of shell history) and print its SHA-256")
    c = sub.add_parser("check-policy", help="parse a policy file and print a summary")
    c.add_argument("--policy", default="config/policy.yaml")
    r = sub.add_parser("report", help="regenerate reports/savings.md from the seeded simulation")
    r.add_argument("--policy", default="config/policy.yaml")
    r.add_argument("--n", type=int, default=6000)
    r.add_argument("--seed", type=int, default=7)
    r.add_argument("--out", default="reports")
    a = ap.parse_args(argv)

    if a.cmd == "hash-key":
        from .policy import hash_key
        print(hash_key(getpass.getpass("secret: ")))
        return 0
    if a.cmd == "check-policy":
        from .policy import PolicyError, load_policy
        try:
            p = load_policy(a.policy)
        except PolicyError as e:
            print(f"INVALID: {e}")
            return 1
        print(f"ok: {len(p.providers)} providers, {len(p.routes)} routes, {len(p.keys)} keys, teams {sorted(p.team_caps_nano)}")
        return 0
    if a.cmd == "serve":
        import uvicorn
        from .app import create_app
        from .clock import SystemClock
        from .core import Gateway
        from .factory import build_providers
        from .policy import load_policy
        p = load_policy(a.policy)
        gw = Gateway(p, build_providers(p, SystemClock()))
        uvicorn.run(create_app(gw), host="127.0.0.1", port=a.port, log_level="warning")
        return 0
    if a.cmd == "report":
        from .sim import build_report
        text, raw = build_report(a.policy, a.n, a.seed)
        out = Path(a.out)
        out.mkdir(exist_ok=True)
        (out / "savings.md").write_text(text, encoding="utf-8")
        (out / "savings.json").write_text(json.dumps(raw, indent=1, default=str), encoding="utf-8")
        print(text)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
