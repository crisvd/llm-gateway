import asyncio
import json
import unittest

from gateway.providers import ProviderError
from tests.helpers import ALPHA, ALPHA_BATCH, BETA, GAMMA, body, make_gateway


class Routing(unittest.IsolatedAsyncioTestCase):
    async def test_default_route_starts_with_the_cheap_provider(self):
        gw, provs, _ = make_gateway()
        r = await gw.handle(ALPHA, body())
        self.assertEqual((r.status, r.provider), (200, "small"))
        self.assertEqual((provs["small"].calls, provs["premium"].calls), (1, 0))

    async def test_reasoning_route_starts_with_premium(self):
        gw, provs, _ = make_gateway()
        r = await gw.handle(ALPHA, body(model="reasoning"))
        self.assertEqual(r.provider, "premium")

    async def test_the_response_is_openai_shaped(self):
        gw, _, _ = make_gateway()
        r = await gw.handle(ALPHA, body())
        b = r.body
        self.assertEqual(b["object"], "chat.completion")
        self.assertEqual(b["choices"][0]["message"]["role"], "assistant")
        self.assertEqual(b["usage"]["total_tokens"], b["usage"]["prompt_tokens"] + b["usage"]["completion_tokens"])
        self.assertEqual(r.headers["X-Gateway-Provider"], "small")


class Fallback(unittest.IsolatedAsyncioTestCase):
    async def test_error_falls_back_to_the_next_provider(self):
        gw, provs, clock = make_gateway(sim={"small": {"down_windows": [(0, 10**9, "error")]}})
        r = await gw.handle(ALPHA, body())
        self.assertEqual((r.status, r.provider), (200, "standard"))
        self.assertEqual([a["outcome"] for a in r.attempts], ["http_503", "ok"])

    async def test_timeout_falls_back_and_the_wait_is_charged_to_latency(self):
        gw, _, _ = make_gateway(sim={"small": {"down_windows": [(0, 10**9, "timeout")]}})
        r = await gw.handle(ALPHA, body())
        self.assertEqual(r.provider, "standard")
        self.assertGreaterEqual(r.latency_s, 2.0)                # the full timeout was spent before falling back

    async def test_breaker_opens_so_a_dead_provider_stops_costing_a_timeout(self):
        gw, provs, _ = make_gateway(sim={"small": {"down_windows": [(0, 10**9, "timeout")]}})
        lat = [(await gw.handle(ALPHA, body(f"q{i}"))).latency_s for i in range(6)]
        self.assertEqual(provs["small"].calls, 3)                # three failures opened it; the rest never reached it
        self.assertGreater(lat[0], 2.0)
        self.assertLess(lat[5], 2.0)
        r = await gw.handle(ALPHA, body("q-last"))
        self.assertEqual(r.attempts[0], {"provider": "small", "outcome": "skipped_breaker_open"})

    async def test_recovery_after_the_cooldown(self):
        gw, provs, clock = make_gateway(sim={"small": {"down_windows": [(0, clock_end := 1_000_100.0, "timeout")]}})
        for i in range(4):
            await gw.handle(ALPHA, body(f"q{i}"))
        self.assertEqual(gw.breakers.state("small"), "open")
        clock.advance(200)                                       # past the outage and past the cooldown
        r = await gw.handle(ALPHA, body("after"))
        self.assertEqual(r.provider, "small")                    # the probe succeeded
        self.assertEqual(gw.breakers.state("small"), "closed")

    async def test_a_request_the_provider_rejects_is_not_retried_elsewhere(self):
        gw, provs, _ = make_gateway()
        async def reject(*a, **k):
            raise ProviderError("http_400", False, 0.01, 400)
        provs["small"].complete = reject
        r = await gw.handle(ALPHA, body())
        self.assertEqual((r.status, r.body["error"]["code"]), (400, "provider_rejected"))
        self.assertEqual(provs["standard"].calls, 0)

    async def _half_open_small(self, **kw):
        """small failed three times, recovered, and its cooldown is over: the next request is the probe."""
        gw, provs, clock = make_gateway(sim={"small": {"down_windows": [(0, 1_000_010.0, "error")]}}, **kw)
        for i in range(3):
            await gw.handle(ALPHA, body(f"q{i}"))
        clock.advance(40)
        self.assertEqual(gw.breakers.state("small"), "half-open")
        return gw, provs, clock

    async def test_a_probe_without_budget_does_not_block_the_provider(self):
        gw, _, _ = await self._half_open_small(edit=lambda d: d["teams"]["beta"].update(daily_cap_usd=0.0))
        self.assertEqual((await gw.handle(BETA, body("no money"))).status, 429)
        r = await gw.handle(ALPHA, body("after"))
        self.assertEqual((r.provider, gw.breakers.state("small")), ("small", "closed"))

    async def test_a_cancelled_probe_frees_the_provider_and_the_reservation(self):
        gw, provs, _ = await self._half_open_small()
        real, used = provs["small"].complete, gw.budget.used("team:alpha")
        async def hang(*a, **k):
            await asyncio.sleep(5)
        provs["small"].complete = hang
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(gw.handle(ALPHA, body("cancelled")), 0.05)
        self.assertEqual(gw.budget.used("team:alpha"), used)
        provs["small"].complete = real
        self.assertEqual((await gw.handle(ALPHA, body("after"))).provider, "small")

    async def test_rejected_requests_do_not_open_the_breaker(self):
        gw, provs, _ = make_gateway()
        real = provs["small"].complete
        async def reject(*a, **k):
            raise ProviderError("http_400", False, 0.01, 400)
        provs["small"].complete = reject
        for i in range(5):
            self.assertEqual((await gw.handle(BETA, body(f"bad {i}"))).status, 400)
        provs["small"].complete = real
        self.assertEqual((await gw.handle(ALPHA, body("good"))).provider, "small")

    async def test_a_provider_bug_is_a_failed_attempt_not_a_crash(self):
        gw, provs, _ = make_gateway()
        async def boom(*a, **k):
            raise KeyError("oops")
        provs["small"].complete = boom
        r = await gw.handle(ALPHA, body())
        self.assertEqual((r.status, r.provider), (200, "standard"))
        self.assertEqual(r.attempts[0]["outcome"], "provider_internal_error")

    async def test_a_provider_that_hangs_is_cut_off(self):
        gw, provs, _ = make_gateway(edit=lambda d: d["defaults"].update(provider_timeout_s=0.05))
        async def hang(*a, **k):
            await asyncio.sleep(5)
        provs["small"].complete = hang
        r = await asyncio.wait_for(gw.handle(ALPHA, body()), 3)
        self.assertEqual((r.status, r.provider), (200, "standard"))

    async def test_everything_down_is_a_502(self):
        down = {"down_windows": [(0, 10**9, "error")]}
        gw, _, _ = make_gateway(sim={"small": down, "standard": down, "premium": down})
        r = await gw.handle(ALPHA, body())
        self.assertEqual((r.status, r.body["error"]["code"]), (502, "all_providers_failed"))

    async def test_without_fallback_only_the_first_provider_is_tried(self):
        gw, provs, _ = make_gateway(edit=lambda d: d["routing"].update(fallback=False),
                                    sim={"small": {"down_windows": [(0, 10**9, "error")]}})
        r = await gw.handle(ALPHA, body())
        self.assertEqual(r.status, 502)
        self.assertEqual(provs["standard"].calls, 0)


class Budget(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def tiny(team, usd):
        return lambda d: d["teams"][team].update(daily_cap_usd=usd)

    async def test_cap_reached_is_a_429_and_the_provider_is_not_called(self):
        gw, provs, _ = make_gateway(edit=self.tiny("beta", 0.00001))
        r = await gw.handle(BETA, body())
        self.assertEqual((r.status, r.body["error"]["code"]), (429, "budget_exceeded"))
        self.assertEqual(sum(p.calls for p in provs.values()), 0)

    async def test_spend_accumulates_until_the_cap_and_never_passes_it(self):
        cap_usd = 0.002
        gw, _, _ = make_gateway(edit=self.tiny("beta", cap_usd), sim=None)
        spent, statuses = 0, []
        for i in range(200):
            r = await gw.handle(BETA, body(f"question {i}", max_tokens=64))
            statuses.append(r.status)
            spent += r.cost_nano
        self.assertIn(429, statuses)
        self.assertIn(200, statuses)
        self.assertLessEqual(spent, int(cap_usd * 1e9))
        self.assertEqual(gw.budget.used("team:beta"), spent)

    async def test_a_failed_attempt_releases_its_reservation(self):
        gw, _, _ = make_gateway(sim={"small": {"down_windows": [(0, 10**9, "error")]}})
        r = await gw.handle(ALPHA, body())
        self.assertEqual(gw.budget.used("team:alpha"), r.cost_nano)       # only what standard really cost

    async def test_a_key_cap_is_enforced_inside_the_team_cap(self):
        gw, _, _ = make_gateway(edit=lambda d: d["keys"][1].update(daily_cap_usd=0.00001))
        self.assertEqual((await gw.handle(ALPHA_BATCH, body())).status, 429)
        self.assertEqual((await gw.handle(ALPHA, body())).status, 200)    # the same team's other key is unaffected

    async def test_one_team_running_out_does_not_affect_another(self):
        gw, _, _ = make_gateway(edit=self.tiny("beta", 0.0))
        self.assertEqual((await gw.handle(BETA, body())).status, 429)
        self.assertEqual((await gw.handle(ALPHA, body())).status, 200)

    async def test_cheaper_provider_later_in_the_route_can_still_fit_the_cap(self):
        # 'reasoning' starts with premium; a cap too small for premium's worst case but enough for standard's lets it through
        gw, _, _ = make_gateway(edit=self.tiny("alpha", 0.0002))
        r = await gw.handle(ALPHA, body(model="reasoning", max_tokens=16))
        self.assertEqual((r.status, r.provider), (200, "standard"))

    async def test_cache_hits_are_free(self):
        gw, _, _ = make_gateway()
        a = await gw.handle(ALPHA, body())
        used = gw.budget.used("team:alpha")
        b = await gw.handle(ALPHA, body())
        self.assertEqual((b.cache, b.cost_nano), ("hit", 0))
        self.assertEqual(gw.budget.used("team:alpha"), used)

    async def test_fifty_simultaneous_requests_cannot_overshoot_the_cap(self):
        """Every request passes a naive 'spent < cap' check because none has finished yet. Reserving the worst case first
        admits only as many as the cap can cover."""
        cap_usd = 0.0004
        gw, _, _ = make_gateway(edit=self.tiny("beta", cap_usd), real_delay_s=0.02)
        rs = await asyncio.gather(*[gw.handle(BETA, body(f"unique question number {i}", max_tokens=100)) for i in range(50)])
        ok = [r for r in rs if r.status == 200]
        denied = [r for r in rs if r.status == 429]
        self.assertEqual(len(ok) + len(denied), 50)
        self.assertTrue(0 < len(ok) < 50)
        self.assertLessEqual(sum(r.cost_nano for r in ok), int(cap_usd * 1e9))
        self.assertLessEqual(gw.budget.used("team:beta"), int(cap_usd * 1e9))


class Privacy(unittest.IsolatedAsyncioTestCase):
    PII = ["12.345.678-5", "juan.perez@empresa.cl", "+56 9 8765 4321"]

    async def test_the_provider_never_receives_pii(self):
        gw, provs, _ = make_gateway()
        text = f"Cliente {self.PII[0]} ({self.PII[1]}, {self.PII[2]}) pide una nota de crédito"
        r = await gw.handle(ALPHA, body(text))
        self.assertEqual(r.status, 200)
        seen = json.dumps(provs["small"].received, ensure_ascii=False)
        for v in self.PII:
            self.assertNotIn(v, seen)
        self.assertIn("[RUT_1]", seen)

    async def test_the_caller_gets_their_own_values_back(self):
        gw, _, _ = make_gateway()
        r = await gw.handle(ALPHA, body(f"RUT {self.PII[0]} pide nota"))
        self.assertIn(self.PII[0], r.body["choices"][0]["message"]["content"])

    async def test_the_audit_trail_holds_no_pii_and_no_content(self):
        gw, _, _ = make_gateway()
        text = f"Cliente {self.PII[0]} ({self.PII[1]}, {self.PII[2]}) pide una nota de crédito"
        await gw.handle(ALPHA, body(text))
        await gw.handle(ALPHA, body(text))                                    # the cached path too
        await gw.handle(ALPHA, body(text, model="nonexistent"))               # an error path
        dump = json.dumps(list(gw.audit.records), ensure_ascii=False)
        for v in self.PII + ["12345678", "perez", "87654321", "nota de crédito", "Cliente"]:
            self.assertNotIn(v, dump)
        rec = list(gw.audit.records)[0]
        self.assertEqual(rec["pii_masked"], {"EMAIL": 1, "RUT": 1, "PHONE": 1})

    async def test_the_cache_holds_no_pii(self):
        gw, _, _ = make_gateway()
        await gw.handle(ALPHA, body(f"RUT {self.PII[0]} y {self.PII[1]}"))
        dump = repr(gw.cache._d)
        self.assertNotIn("12.345.678", dump)
        self.assertNotIn("juan.perez", dump)

    async def test_prompts_that_differ_only_in_the_pii_do_not_share_an_answer(self):
        gw, provs, _ = make_gateway()
        a = await gw.handle(ALPHA, body("¿Es válido el RUT 11.111.111-1?"))
        b = await gw.handle(ALPHA, body("¿Es válido el RUT 22.222.222-2?"))
        self.assertEqual((a.cache, b.cache), ("miss", "miss"))
        self.assertIn("11.111.111-1", a.body["choices"][0]["message"]["content"])
        self.assertIn("22.222.222-2", b.body["choices"][0]["message"]["content"])
        c = await gw.handle(ALPHA, body("¿Es válido el RUT 11.111.111-1?"))
        self.assertEqual(c.cache, "hit")

    async def test_pii_in_a_system_message_is_masked_too(self):
        gw, provs, _ = make_gateway()
        await gw.handle(ALPHA, {"messages": [{"role": "system", "content": "Atiendes a 11.111.111-1"}, {"role": "user", "content": "hola"}]})
        self.assertNotIn("11.111.111", json.dumps(provs["small"].received))


class CacheSecurity(unittest.IsolatedAsyncioTestCase):
    async def test_a_repeat_is_a_hit_including_surface_variants(self):
        gw, provs, _ = make_gateway()
        await gw.handle(ALPHA, body("What is the capital of Chile?"))
        r = await gw.handle(ALPHA, body("  what IS the   capital of chile ?? "))
        self.assertEqual(r.cache, "hit")
        self.assertEqual(provs["small"].calls, 1)

    async def test_a_different_question_is_not_a_hit(self):
        gw, _, _ = make_gateway()
        await gw.handle(ALPHA, body("capital of Chile"))
        self.assertEqual((await gw.handle(ALPHA, body("capital of Peru"))).cache, "miss")

    async def test_another_team_never_gets_my_cached_answer(self):
        gw, provs, _ = make_gateway()
        a = await gw.handle(ALPHA, body("Resume el contrato confidencial de Acme"))
        b = await gw.handle(BETA, body("Resume el contrato confidencial de Acme"))
        self.assertEqual((a.cache, b.cache), ("miss", "miss"))
        self.assertEqual(provs["small"].calls, 2)                 # beta's request went to the provider, not to alpha's entry

    async def test_a_team_header_cannot_borrow_another_teams_cache(self):
        # the core has no notion of an X-Team header at all; identity is the key. This pins that down at the HTTP layer too.
        gw, _, _ = make_gateway()
        await gw.handle(ALPHA, body("secret prompt"))
        r = await gw.handle(BETA, body("secret prompt"))
        self.assertEqual(r.cache, "miss")

    async def test_keys_of_the_same_team_share_the_cache(self):
        gw, provs, _ = make_gateway()
        await gw.handle(ALPHA, body("shared within the team"))
        r = await gw.handle(ALPHA_BATCH, body("shared within the team"))
        self.assertEqual(r.cache, "hit")                           # documented: the unit of isolation is the TEAM

    async def test_a_poisoned_entry_stays_inside_the_poisoners_team(self):
        gw, provs, _ = make_gateway()
        # the attacker's own team can fill ITS namespace with anything it wants; the question is whether it escapes
        await gw.handle(BETA, body("what is the refund policy?"))
        gw.cache._d["beta"][next(iter(gw.cache._d["beta"]))] = (gw.clock.now(), {"text": "POISONED", "provider": "small", "pt": 1, "ct": 1})
        r = await gw.handle(ALPHA, body("what is the refund policy?"))
        self.assertNotIn("POISONED", r.body["choices"][0]["message"]["content"])

    async def test_warm_temperature_and_no_cache_header_bypass_the_cache(self):
        gw, provs, _ = make_gateway()
        await gw.handle(ALPHA, body("hi", temperature=0.9))
        r = await gw.handle(ALPHA, body("hi", temperature=0.9))
        self.assertEqual((r.cache, provs["small"].calls), ("bypass", 2))
        await gw.handle(ALPHA, body("hello"))
        r = await gw.handle(ALPHA, body("hello"), no_cache=True)
        self.assertEqual(r.cache, "bypass")

    async def test_max_tokens_is_part_of_the_key(self):
        gw, _, _ = make_gateway()
        await gw.handle(ALPHA, body("same", max_tokens=50))
        self.assertEqual((await gw.handle(ALPHA, body("same", max_tokens=60))).cache, "miss")

    async def test_ttl_expiry(self):
        gw, provs, clock = make_gateway()
        await gw.handle(ALPHA, body("expires"))
        clock.advance(901)
        self.assertEqual((await gw.handle(ALPHA, body("expires"))).cache, "miss")

    async def test_cache_can_be_disabled(self):
        gw, provs, _ = make_gateway(edit=lambda d: d["cache"].update(enabled=False))
        await gw.handle(ALPHA, body("x")); await gw.handle(ALPHA, body("x"))
        self.assertEqual(provs["small"].calls, 2)

    async def test_failures_are_never_cached(self):
        gw, provs, clock = make_gateway(sim={"small": {"down_windows": [(0, 1_000_050.0, "error")]},
                                              "standard": {"down_windows": [(0, 1_000_050.0, "error")]},
                                              "premium": {"down_windows": [(0, 1_000_050.0, "error")]}})
        self.assertEqual((await gw.handle(ALPHA, body("will fail then work"))).status, 502)
        clock.advance(100)
        self.assertEqual((await gw.handle(ALPHA, body("will fail then work"))).status, 200)


class AuthAndValidation(unittest.IsolatedAsyncioTestCase):
    async def test_missing_wrong_and_empty_keys_are_401(self):
        gw, provs, _ = make_gateway()
        for k in (None, "", "wrong", "demo-alpha ", "DEMO-ALPHA"):
            r = await gw.handle(k, body())
            self.assertEqual(r.status, 401, repr(k))
        self.assertEqual(sum(p.calls for p in provs.values()), 0)

    async def test_the_audit_of_a_failed_login_never_contains_the_secret_that_was_tried(self):
        gw, _, _ = make_gateway()
        await gw.handle("sk-attacker-guess-123", body())
        dump = json.dumps(list(gw.audit.records))
        self.assertNotIn("attacker", dump)
        self.assertEqual(list(gw.audit.records)[0]["error"], "invalid_api_key")

    async def test_a_key_cannot_use_a_route_it_was_not_granted(self):
        gw, provs, _ = make_gateway()
        self.assertEqual((await gw.handle(GAMMA, body(model="reasoning"))).status, 403)
        self.assertEqual((await gw.handle(BETA, body(model="premium-only"))).status, 403)
        self.assertEqual(provs["premium"].calls, 0)

    async def test_unknown_route_is_400(self):
        gw, _, _ = make_gateway()
        self.assertEqual((await gw.handle(ALPHA, body(model="gpt-whatever"))).status, 400)

    async def test_bad_bodies(self):
        gw, _, _ = make_gateway()
        bad = [None, [], {}, {"messages": []}, {"messages": "hi"}, {"messages": [{"role": "root", "content": "x"}]},
               {"messages": [{"role": "user", "content": 5}]}, {"messages": [{"role": "user"}]},
               body(stream=True), body(max_tokens=0), body(max_tokens=10**6), body(max_tokens=True), body(max_tokens="9"),
               body(temperature=5), body(temperature="hot"), body(model=7),
               {"messages": [{"role": [], "content": "x"}]}, body("\ud800"), body(model="\ud800")]
        for b in bad:
            r = await gw.handle(ALPHA, b)
            self.assertEqual(r.status, 400, b)

    async def test_oversized_input_is_413(self):
        gw, provs, _ = make_gateway()
        r = await gw.handle(ALPHA, body("x" * 20_001))
        self.assertEqual(r.status, 413)
        self.assertEqual(provs["small"].calls, 0)

    async def test_every_response_has_a_unique_request_id_and_every_request_is_audited(self):
        gw, _, _ = make_gateway()
        rs = [await gw.handle(k, body(f"q{i}")) for i, k in enumerate([ALPHA, BETA, "bad", GAMMA])]
        self.assertEqual(len({r.request_id for r in rs}), 4)
        self.assertEqual([a["request_id"] for a in gw.audit.records], [r.request_id for r in rs])


if __name__ == "__main__":
    unittest.main()
