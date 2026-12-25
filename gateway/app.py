"""The HTTP face: an OpenAI-compatible POST /v1/chat/completions plus /v1/usage and /healthz.

The caller's team comes ONLY from the API key. Headers such as X-Team are ignored on purpose: identity in a header the
client controls is exactly the spoofing this gateway exists to prevent."""
from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .core import Gateway
from .policy import NANO


def _bearer(request: Request) -> str | None:
    h = request.headers.get("authorization", "")
    return h[7:].strip() if h[:7].lower() == "bearer " else None


def create_app(gateway: Gateway) -> FastAPI:
    app = FastAPI(title="llm-gateway", docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        try:
            body = await request.json()
        except ValueError:
            body = None
        no_cache = "no-cache" in request.headers.get("cache-control", "").lower()
        res = await gateway.handle(_bearer(request), body, no_cache=no_cache)
        return JSONResponse(res.body, status_code=res.status, headers=res.headers or {"X-Request-Id": res.request_id})

    @app.get("/v1/usage")
    async def usage(request: Request):
        key = gateway._lookup(_bearer(request))
        if key is None:
            return JSONResponse({"error": {"code": "invalid_api_key", "message": "invalid or missing API key"}}, status_code=401)
        out = {}
        for scope in (f"team:{key.team}", f"key:{key.id}"):
            cap = gateway.budget.caps.get(scope)
            out[scope] = {"used_usd": gateway.budget.used(scope) / NANO, "cap_usd": None if cap is None else cap / NANO}
        return out

    @app.get("/healthz")
    async def health():
        return {"ok": True, "breakers": {n: gateway.breakers.state(n) for n in gateway.providers}}

    return app
