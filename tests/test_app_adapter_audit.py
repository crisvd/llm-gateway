import json
import tempfile
import unittest
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from gateway.app import create_app
from gateway.audit import AuditLog, verify_chain
from gateway.factory import build_providers
from gateway.policy import ProviderSpec
from gateway.providers import OpenAICompatProvider, ProviderError
from tests.helpers import ALPHA, BETA, body, make_gateway, make_policy


def auth(k):
    return {"Authorization": f"Bearer {k}"}


class Http(unittest.TestCase):
    def setUp(self):
        self.gw, self.provs, _ = make_gateway()
        self.c = TestClient(create_app(self.gw))

    def test_happy_path_and_headers(self):
        r = self.c.post("/v1/chat/completions", json=body(), headers=auth(ALPHA))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["object"], "chat.completion")
        self.assertEqual((r.headers["x-gateway-provider"], r.headers["x-gateway-cache"]), ("small", "miss"))
        self.assertTrue(r.headers["x-request-id"])

    def test_errors_carry_a_request_id_too(self):
        r = self.c.post("/v1/chat/completions", json=body(), headers=auth("nope"))
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.json()["error"]["code"], "invalid_api_key")
        self.assertTrue(r.headers["x-request-id"])

    def test_invalid_json_is_400_not_500(self):
        r = self.c.post("/v1/chat/completions", content=b"{not json", headers={**auth(ALPHA), "content-type": "application/json"})
        self.assertEqual(r.status_code, 400)

    def test_a_forged_team_header_changes_nothing(self):
        self.c.post("/v1/chat/completions", json=body("private"), headers=auth(ALPHA))
        r = self.c.post("/v1/chat/completions", json=body("private"), headers={**auth(BETA), "X-Team": "alpha", "X-Team-Id": "alpha",
                                                                              "X-Forwarded-For": "alpha"})
        self.assertEqual(r.headers["x-gateway-cache"], "miss")
        self.assertEqual(self.provs["small"].calls, 2)

    def test_a_forged_team_in_the_body_changes_nothing(self):
        self.c.post("/v1/chat/completions", json=body("private2"), headers=auth(ALPHA))
        r = self.c.post("/v1/chat/completions", json={**body("private2"), "team": "alpha", "user": "alpha"}, headers=auth(BETA))
        self.assertEqual(r.headers["x-gateway-cache"], "miss")

    def test_budget_429(self):
        gw, _, _ = make_gateway(edit=lambda d: d["teams"]["beta"].update(daily_cap_usd=0.0))
        r = TestClient(create_app(gw)).post("/v1/chat/completions", json=body(), headers=auth(BETA))
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (429, "budget_exceeded"))

    def test_usage_shows_only_the_callers_own_team(self):
        self.c.post("/v1/chat/completions", json=body(), headers=auth(ALPHA))
        u = self.c.get("/v1/usage", headers=auth(ALPHA)).json()
        self.assertEqual(set(u), {"team:alpha", "key:alpha-app"})
        self.assertGreater(u["team:alpha"]["used_usd"], 0)
        self.assertEqual(self.c.get("/v1/usage", headers=auth(BETA)).json()["team:beta"]["used_usd"], 0)
        self.assertEqual(self.c.get("/v1/usage").status_code, 401)

    def test_health_and_no_docs_surface(self):
        self.assertTrue(self.c.get("/healthz").json()["ok"])
        for path in ("/docs", "/redoc", "/openapi.json"):
            self.assertEqual(self.c.get(path).status_code, 404, path)

    def test_streaming_is_refused_explicitly(self):
        r = self.c.post("/v1/chat/completions", json=body(stream=True), headers=auth(ALPHA))
        self.assertEqual(r.status_code, 400)
        self.assertIn("streaming", r.json()["error"]["message"])


def spec():
    return ProviderSpec("ext", "openai", 1000, 2000, base_url="https://llm.example.test/v1", model="m-1", api_key_env="K")


class Adapter(unittest.IsolatedAsyncioTestCase):
    async def call(self, handler):
        seen = {}
        def h(request):
            seen["req"] = request
            return handler(request)
        p = OpenAICompatProvider(spec(), "sk-test-secret", httpx.MockTransport(h))
        try:
            return await p.complete([{"role": "user", "content": "hi"}], 50, 0.0, 1.0), seen
        except ProviderError as e:
            return e, seen

    OK = {"choices": [{"message": {"content": "hello"}}], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}

    async def test_success_and_exactly_what_is_sent(self):
        r, seen = await self.call(lambda req: httpx.Response(200, json=self.OK))
        self.assertEqual((r.text, r.prompt_tokens, r.completion_tokens), ("hello", 7, 3))
        req = seen["req"]
        self.assertEqual(str(req.url), "https://llm.example.test/v1/chat/completions")
        self.assertEqual(req.headers["authorization"], "Bearer sk-test-secret")
        self.assertEqual(json.loads(req.content), {"model": "m-1", "messages": [{"role": "user", "content": "hi"}],
                                                   "max_tokens": 50, "temperature": 0.0})

    async def test_which_errors_deserve_a_fallback(self):
        for status, retry in ((429, True), (500, True), (503, True), (400, False), (401, False), (404, False)):
            e, _ = await self.call(lambda req, s=status: httpx.Response(s, json={}))
            self.assertIsInstance(e, ProviderError)
            self.assertEqual((e.kind, e.retryable), (f"http_{status}", retry), status)

    async def test_timeout_and_network_errors_are_retryable(self):
        def to(req): raise httpx.ReadTimeout("slow")
        def net(req): raise httpx.ConnectError("down")
        e1, _ = await self.call(to)
        e2, _ = await self.call(net)
        self.assertEqual((e1.kind, e1.retryable), ("timeout", True))
        self.assertEqual((e2.kind, e2.retryable), ("network_error", True))

    async def test_a_malformed_answer_is_a_failed_attempt(self):
        e, _ = await self.call(lambda req: httpx.Response(200, json={"nope": 1}))
        self.assertEqual((e.kind, e.retryable), ("bad_response", True))
        e, _ = await self.call(lambda req: httpx.Response(200, content=b"<html>"))
        self.assertEqual(e.kind, "bad_response")
        e, _ = await self.call(lambda req: httpx.Response(200, json={**self.OK, "choices": [{"message": {"content": None}}]}))
        self.assertEqual((e.kind, e.retryable), ("bad_response", True))

    def test_a_missing_api_key_refuses_to_start(self):
        pol = make_policy(lambda d: (d["providers"].update(ext={"kind": "openai", "input_usd_per_mtok": 1, "output_usd_per_mtok": 2,
                                                              "base_url": "https://x.test/v1", "model": "m", "api_key_env": "LLMGW_TEST_KEY"}),
                                     d["routes"].update(ext=["ext"])))
        with self.assertRaises(RuntimeError) as cm:
            build_providers(pol, None, env={})
        self.assertIn("LLMGW_TEST_KEY", str(cm.exception))
        self.assertNotIn("sk-", str(cm.exception))

    async def test_the_key_never_reaches_the_audit_trail(self):
        pol = make_policy(lambda d: (d["providers"].update(ext={"kind": "openai", "input_usd_per_mtok": 1, "output_usd_per_mtok": 2,
                                                               "base_url": "https://x.test/v1", "model": "m", "api_key_env": "LLMGW_TEST_KEY"}),
                                     d["routes"].update(ext=["ext"]), d["keys"][0]["routes"].append("ext")))
        from gateway.clock import VirtualClock
        from gateway.core import Gateway
        provs = build_providers(pol, VirtualClock(), env={"LLMGW_TEST_KEY": "sk-live-very-secret"},
                                transport=httpx.MockTransport(lambda r: httpx.Response(200, json=self.OK)))
        gw = Gateway(pol, provs, audit=AuditLog())
        r = await gw.handle(ALPHA, body(model="ext"))
        self.assertEqual((r.status, r.provider), (200, "ext"))
        self.assertNotIn("sk-live-very-secret", json.dumps(list(gw.audit.records)) + json.dumps(r.body) + json.dumps(r.headers))


class AuditChain(unittest.TestCase):
    def test_chain_detects_edits_and_deletions(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "audit.jsonl"
            log = AuditLog(str(path))
            for i in range(5):
                log.write({"request_id": str(i), "status": 200})
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertIsNone(verify_chain(lines))
            edited = list(lines); edited[2] = edited[2].replace('"status": 200', '"status": 500')
            self.assertEqual(verify_chain(edited), 3)          # the line AFTER the edited one no longer matches
            self.assertEqual(verify_chain(lines[:1] + lines[2:]), 1)
            self.assertEqual(verify_chain(lines[1:]), 0)

    def test_a_restart_continues_the_chain(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "audit.jsonl"
            for run in range(3):
                log = AuditLog(str(path))
                log.write({"request_id": f"{run}-ñ"})
                log.write({"request_id": f"{run}-b"})
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 6)
            self.assertIsNone(verify_chain(lines))
            self.assertEqual(verify_chain(lines[:2] + lines[3:]), 2)

    def test_KNOWN_LIMIT_cutting_the_end_needs_an_external_anchor(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "audit.jsonl"
            log = AuditLog(str(path))
            for i in range(3):
                log.write({"request_id": str(i)})
            self.assertIsNone(verify_chain(path.read_text(encoding="utf-8").splitlines()[:-1]))

    def test_records_are_written_as_one_json_object_per_line(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "a.jsonl"
            AuditLog(str(path)).write({"a": "línea\ncon salto"})
            self.assertEqual(len(path.read_text(encoding="utf-8").splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
