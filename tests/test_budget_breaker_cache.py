import threading
import time
import unittest

from gateway.breaker import Breakers
from gateway.budget import Budget
from gateway.cache import Cache, cache_key, normalize_text
from gateway.clock import VirtualClock


class Reserving(unittest.TestCase):
    def setUp(self):
        self.clock = VirtualClock()
        self.b = Budget({"team:a": 100, "key:k": 60}, 86_400, self.clock)

    def test_reserve_settle_release(self):
        r = self.b.reserve(["team:a"], 40)
        self.assertEqual(self.b.used("team:a"), 40)
        self.b.settle(r, 25)                          # the real cost was lower than the worst case
        self.assertEqual(self.b.used("team:a"), 25)
        r2 = self.b.reserve(["team:a"], 30)
        self.b.release(r2)                            # the call failed
        self.assertEqual(self.b.used("team:a"), 25)

    def test_all_scopes_or_none(self):
        self.assertIsNone(self.b.reserve(["team:a", "key:k"], 70))          # fits the team, not the key
        self.assertEqual((self.b.used("team:a"), self.b.used("key:k")), (0, 0))   # and nothing was left half-reserved

    def test_settle_twice_is_harmless(self):
        r = self.b.reserve(["team:a"], 40)
        self.b.settle(r, 40)
        self.b.settle(r, 0)
        self.assertEqual(self.b.used("team:a"), 40)

    def test_window_rolls_over_and_a_late_settlement_does_not_corrupt_the_new_one(self):
        r = self.b.reserve(["team:a"], 90)
        self.clock.advance(86_400)
        self.assertEqual(self.b.used("team:a"), 0)
        self.b.settle(r, 90)
        self.assertEqual(self.b.used("team:a"), 0)
        self.assertIsNotNone(self.b.reserve(["team:a"], 100))

    def test_an_uncapped_scope_is_unlimited(self):
        self.assertIsNotNone(self.b.reserve(["team:other"], 10**15))

    def test_concurrent_reservations_never_exceed_the_cap(self):
        b = Budget({"s": 1000}, 86_400, self.clock)
        won = []
        def worker():
            r = b.reserve(["s"], 10)
            if r:
                won.append(1)
        ts = [threading.Thread(target=worker) for _ in range(300)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(len(won), 100)
        self.assertEqual(b.used("s"), 1000)


class NaiveBudget:
    """The check-then-add version everyone writes first. Kept in the tests to PROVE the race exists."""
    def __init__(self, cap):
        self.cap, self.spent = cap, 0
    def charge(self, amount):
        if self.spent + amount <= self.cap:
            time.sleep(0.0005)                      # the provider call: other requests run meanwhile
            self.spent += amount
            return True
        return False


class TheRaceIsReal(unittest.TestCase):
    def test_check_then_add_overshoots_the_cap(self):
        n = NaiveBudget(100)
        ts = [threading.Thread(target=lambda: n.charge(10)) for _ in range(40)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertGreater(n.spent, 100)            # 40 x 10 = 400 got through a cap of 100 (typically all of them)


class Breaker(unittest.TestCase):
    def setUp(self):
        self.clock = VirtualClock()
        self.br = Breakers(3, 30, self.clock)

    def test_opens_after_consecutive_failures_and_recovers_through_one_probe(self):
        for _ in range(3):
            self.assertTrue(self.br.allow("p"))
            self.br.failure("p")
        self.assertEqual(self.br.state("p"), "open")
        self.assertFalse(self.br.allow("p"))
        self.clock.advance(31)
        self.assertEqual(self.br.state("p"), "half-open")
        self.assertTrue(self.br.allow("p"))          # the probe
        self.assertFalse(self.br.allow("p"))         # only one while it is in flight
        self.br.success("p")
        self.assertEqual(self.br.state("p"), "closed")

    def test_a_failed_probe_reopens_immediately(self):
        for _ in range(3):
            self.br.failure("p")
        self.clock.advance(31)
        self.assertTrue(self.br.allow("p"))
        self.br.failure("p")
        self.assertEqual(self.br.state("p"), "open")

    def test_a_success_resets_the_failure_count(self):
        self.br.failure("p"); self.br.failure("p"); self.br.success("p"); self.br.failure("p"); self.br.failure("p")
        self.assertEqual(self.br.state("p"), "closed")

    def test_disabled_breaker_never_blocks(self):
        br = Breakers(1, 30, self.clock, enabled=False)
        for _ in range(5):
            br.failure("p")
        self.assertTrue(br.allow("p"))


class CacheBehaviour(unittest.TestCase):
    def setUp(self):
        self.clock = VirtualClock()
        self.c = Cache(100, 2, self.clock)

    def test_hit_miss_and_ttl(self):
        self.c.put("a", "k", {"v": 1})
        self.assertEqual(self.c.get("a", "k"), {"v": 1})
        self.clock.advance(101)
        self.assertIsNone(self.c.get("a", "k"))

    def test_teams_do_not_see_each_other(self):
        self.c.put("a", "k", {"v": "a's answer"})
        self.assertIsNone(self.c.get("b", "k"))

    def test_one_team_cannot_evict_another(self):
        self.c.put("a", "keep", {"v": 1})
        for i in range(50):
            self.c.put("b", f"n{i}", {"v": i})
        self.assertEqual(self.c.get("a", "keep"), {"v": 1})
        self.assertEqual(self.c.size("b"), 2)

    def test_lru_within_a_team(self):
        self.c.put("a", "1", {}); self.c.put("a", "2", {}); self.c.get("a", "1"); self.c.put("a", "3", {})
        self.assertIsNotNone(self.c.get("a", "1"))
        self.assertIsNone(self.c.get("a", "2"))

    def test_normalisation(self):
        self.assertEqual(normalize_text("  What IS   the capital?? "), normalize_text("what is the capital"))
        self.assertNotEqual(normalize_text("capital of Chile"), normalize_text("capital of Peru"))

    def test_the_key_depends_on_everything_that_changes_the_answer(self):
        base = dict(secret=b"s" * 32, team="a", route="default", messages=[{"role": "user", "content": "hola"}],
                    max_tokens=100, temperature=0.0, pii_values=[], normalize=True)
        k = cache_key(**base)
        for change in ({"team": "b"}, {"route": "reasoning"}, {"max_tokens": 101}, {"temperature": 0.2},
                       {"pii_values": ["12.345.678-5"]}, {"messages": [{"role": "user", "content": "chao"}]},
                       {"secret": b"t" * 32}):
            self.assertNotEqual(k, cache_key(**{**base, **change}), change)
        self.assertEqual(k, cache_key(**{**base, "messages": [{"role": "user", "content": "  HOLA "}]}))
        self.assertNotEqual(k, cache_key(**{**base, "normalize": False, "messages": [{"role": "user", "content": "  HOLA "}]}))


if __name__ == "__main__":
    unittest.main()
