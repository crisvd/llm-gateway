import unittest

from gateway.sim import build_report, build_workload, run
from tests.helpers import ROOT

POLICY = str(ROOT / "config" / "policy.yaml")


class Simulation(unittest.TestCase):
    def test_the_workload_is_deterministic_per_seed(self):
        a, b, c = build_workload(300, 7), build_workload(300, 7), build_workload(300, 8)
        self.assertEqual([(r.text, r.team) for r in a], [(r.text, r.team) for r in b])
        self.assertNotEqual([r.text for r in a], [r.text for r in c])

    def test_the_report_numbers_repeat_exactly(self):
        t1, r1 = build_report(POLICY, 400, 3)
        t2, r2 = build_report(POLICY, 400, 3)
        self.assertEqual(t1, t2)
        self.assertEqual(r1, r2)

    def test_basic_invariants_of_the_experiments(self):
        _, r = build_report(POLICY, 600, 5)
        self.assertLess(r["routing"]["routed_usd"], r["routing"]["always_premium_usd"])
        self.assertLessEqual(r["cache"]["norm_usd"], r["cache"]["off_usd"])
        self.assertGreaterEqual(r["cache"]["norm_hits"], r["cache"]["exact_hits"])
        self.assertGreaterEqual(r["cache"]["shared_hits"], r["cache"]["norm_hits"])     # isolation can only cost hits
        for mode, d in r["outage"].items():
            self.assertGreater(d["no fallback, no breaker (a plain proxy)"]["failed"], 0)
            self.assertEqual(d["fallback only"]["failed"], 0)
            self.assertEqual(d["fallback + breaker (default)"]["failed"], 0)
        t = r["outage"]["timeout"]
        self.assertLess(t["fallback + breaker (default)"]["wasted_s"], t["fallback only"]["wasted_s"])
        self.assertGreater(r["burst"]["naive_spent_usd"], r["burst"]["cap_usd"])
        self.assertLessEqual(r["burst"]["reserve_spent_usd"], r["burst"]["cap_usd"])

    def test_pii_requests_barely_hit_the_cache(self):
        m = run(POLICY, build_workload(1500, 7))
        self.assertLess(m.hit_rate_pii, 0.15)
        self.assertGreater(m.hit_rate_plain, 0.4)


if __name__ == "__main__":
    unittest.main()
