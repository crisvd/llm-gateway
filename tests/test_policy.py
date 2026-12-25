import copy
import unittest

from gateway.policy import PolicyError, hash_key, load_policy, parse_policy
from tests.helpers import BASE, ROOT


def bad(edit):
    d = copy.deepcopy(BASE)
    edit(d)
    return d


class PolicyLoading(unittest.TestCase):
    def test_the_shipped_policy_loads(self):
        p = load_policy(ROOT / "config" / "policy.yaml")
        self.assertEqual(set(p.routes), {"default", "reasoning", "premium-only"})
        self.assertEqual(p.providers["small"].in_nano_per_token, 100)            # $0.10/Mtok = 100 nano-USD/token
        self.assertEqual(p.team_caps_nano["alpha"], 5_000_000_000)

    def test_rejections(self):
        cases = {
            "unknown top-level field": lambda d: d.update(extra=1),
            "wrong version": lambda d: d.update(version=2),
            "route to a missing provider": lambda d: d["routes"].update(x=["nope"]),
            "empty route": lambda d: d["routes"].update(x=[]),
            "provider twice in a route": lambda d: d["routes"].update(x=["small", "small"]),
            "default route missing": lambda d: d["defaults"].update(route="nope"),
            "negative price": lambda d: d["providers"]["small"].update(input_usd_per_mtok=-1),
            "unknown provider field": lambda d: d["providers"]["small"].update(color="red"),
            "openai provider without a key variable": lambda d: d["providers"].update(
                o={"kind": "openai", "input_usd_per_mtok": 1, "output_usd_per_mtok": 1, "base_url": "http://x", "model": "m"}),
            "negative team cap": lambda d: d["teams"]["alpha"].update(daily_cap_usd=-1),
            "key for a team with no cap": lambda d: d["keys"][0].update(team="ghost"),
            "plaintext secret instead of a hash": lambda d: d["keys"][0].update(sha256="demo-alpha"),
            "key route that does not exist": lambda d: d["keys"][0].update(routes=["ghost"]),
            "duplicate key id": lambda d: d["keys"][1].update(id="alpha-app"),
            "duplicate secret": lambda d: d["keys"][1].update(sha256=d["keys"][0]["sha256"]),
            "zero timeout": lambda d: d["defaults"].update(provider_timeout_s=0),
        }
        for name, edit in cases.items():
            with self.subTest(name), self.assertRaises(PolicyError):
                parse_policy(bad(edit))

    def test_the_policy_never_stores_a_secret(self):
        text = (ROOT / "config" / "policy.yaml").read_text(encoding="utf-8")
        for secret in ("demo-alpha", "demo-beta", "demo-gamma"):
            self.assertNotIn(f'"{secret}"', text)
            self.assertIn(hash_key(secret), text)


if __name__ == "__main__":
    unittest.main()
