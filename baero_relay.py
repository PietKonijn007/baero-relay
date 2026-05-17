"""
BAERO LLM proxy relay.

Cline's OpenAI-Compatible provider can set custom headers but cannot inject
JSON body fields. The BAERO LiteLLM proxy requires a `user` field in the body,
so this relay sits between Cline and the upstream proxy and adds it.

Configuration is read from a `.env` file next to this script (or from the
existing process environment, which takes precedence). Required keys:

    NETAPP_USER=your-netapp-id
    BAERO_KEY=sk-xxxx
    BAERO_UPSTREAM=https://llm-proxy-api.baero.openeng.netapp.com
    BAERO_RELAY_PORT=4000

Optional fallback (used when BAERO is unreachable, e.g. VPN is off):

    FALLBACK_ANTHROPIC_KEY=sk-ant-...
    FALLBACK_ANTHROPIC_URL=https://api.anthropic.com
    BAERO_HEALTH_PATH=/v1/models      # endpoint used to probe BAERO
    BAERO_HEALTH_TIMEOUT=2            # seconds
    BAERO_HEALTH_TTL=30               # cache the probe result for N seconds

When `FALLBACK_ANTHROPIC_KEY` is set, every incoming request first checks
whether BAERO is reachable. If it is, the request is forwarded to BAERO with
the usual `user` injection and field stripping. If it is not, the request is
forwarded to the Anthropic API directly using `x-api-key` auth, with no body
mutation.

Then point your client at:
    Base URL:  http://localhost:<port>          (Anthropic format, /v1/messages)
    Base URL:  http://localhost:<port>/v1       (OpenAI-Compatible)
    API Key:   anything (relay supplies the real key)

Streaming responses are forwarded chunk-by-chunk so token-by-token UIs work.
"""

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader. Existing environment variables win."""
    if not path.is_file():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


_load_dotenv(Path(os.environ.get("BAERO_ENV_FILE") or (Path(__file__).resolve().parent / ".env")))

UPSTREAM = os.environ.get(
    "BAERO_UPSTREAM",
    "https://llm-proxy-api.baero.openeng.netapp.com",
).rstrip("/")
USER = os.environ["NETAPP_USER"]
KEY = os.environ["BAERO_KEY"]
# Comma-separated list of top-level JSON body fields to strip before
# forwarding (e.g. "temperature,top_p" for models that reject them).
STRIP_FIELDS = {
    f.strip()
    for f in os.environ.get("BAERO_STRIP_FIELDS", "").split(",")
    if f.strip()
}

# Optional fallback to direct Anthropic API when BAERO is unreachable.
FALLBACK_KEY = os.environ.get("FALLBACK_ANTHROPIC_KEY", "").strip()
FALLBACK_URL = os.environ.get(
    "FALLBACK_ANTHROPIC_URL", "https://api.anthropic.com"
).rstrip("/")
HEALTH_PATH = os.environ.get("BAERO_HEALTH_PATH", "/v1/models")
HEALTH_TIMEOUT = float(os.environ.get("BAERO_HEALTH_TIMEOUT", "2"))
HEALTH_TTL = float(os.environ.get("BAERO_HEALTH_TTL", "30"))

# Hop-by-hop and auth-bearing headers we should not forward as-is.
_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "authorization",  # we set our own
    "x-api-key",      # we set our own when falling back to Anthropic
    "accept-encoding",  # let httpx negotiate
}

app = FastAPI()


# ---------------------------------------------------------------------------
# Upstream health check (used to decide BAERO vs. Anthropic fallback).
# ---------------------------------------------------------------------------

_health_lock = asyncio.Lock()
# `checked` is None until the first probe completes, so requests early in the
# process lifetime always re-probe instead of trusting the default value.
_health_state: dict = {"checked": None, "ok": True}


async def _probe_upstream() -> bool:
    """Return True if BAERO appears reachable. Cheap, with a short timeout."""
    try:
        async with httpx.AsyncClient(timeout=HEALTH_TIMEOUT) as client:
            r = await client.get(
                f"{UPSTREAM}{HEALTH_PATH}",
                headers={"Authorization": f"Bearer {KEY}"},
            )
        # Any HTTP response (even 401) means we can talk to the upstream.
        return r.status_code < 500
    except Exception:
        return False


async def upstream_healthy() -> bool:
    """Cached health check. If no fallback is configured, always returns True."""
    if not FALLBACK_KEY:
        return True
    now = time.monotonic()
    last = _health_state["checked"]
    if last is not None and now - last < HEALTH_TTL:
        return _health_state["ok"]
    async with _health_lock:
        now = time.monotonic()
        last = _health_state["checked"]
        if last is not None and now - last < HEALTH_TTL:
            return _health_state["ok"]
        ok = await _probe_upstream()
        if ok != _health_state["ok"] or last is None:
            target = "BAERO" if ok else "Anthropic fallback"
            print(f"[baero-relay] upstream health: routing to {target}", file=sys.stderr, flush=True)
        _health_state["ok"] = ok
        _health_state["checked"] = now
        return ok


@app.get("/__health")
async def relay_health() -> JSONResponse:
    ok = await upstream_healthy()
    return JSONResponse(
        {
            "upstream": UPSTREAM,
            "upstream_healthy": ok,
            "fallback_configured": bool(FALLBACK_KEY),
            "active_target": UPSTREAM if ok or not FALLBACK_KEY else FALLBACK_URL,
        }
    )


# ---------------------------------------------------------------------------
# Request relay.
# ---------------------------------------------------------------------------


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"])
async def relay(path: str, request: Request):
    body = await request.body()
    is_stream = False

    use_baero = await upstream_healthy()
    if use_baero or not FALLBACK_KEY:
        target_base = UPSTREAM
        auth_header = ("Authorization", f"Bearer {KEY}")
        inject_user = True
        strip = STRIP_FIELDS
    else:
        target_base = FALLBACK_URL
        auth_header = ("x-api-key", FALLBACK_KEY)
        inject_user = False
        strip = set()

    # Mutate JSON body for BAERO (`user` injection, optional field stripping).
    # Leave the body untouched when falling back to the real Anthropic API.
    if request.method == "POST" and body:
        try:
            data = json.loads(body)
            if isinstance(data, dict):
                if inject_user:
                    data["user"] = USER
                for field in strip:
                    data.pop(field, None)
                is_stream = bool(data.get("stream"))
                body = json.dumps(data).encode()
            elif isinstance(data, dict) is False:
                # Body is JSON but not an object; still try to detect streaming.
                is_stream = False
        except json.JSONDecodeError:
            pass

    headers = {
        k: v for k, v in request.headers.items() if k.lower() not in _HOP_BY_HOP
    }
    headers[auth_header[0]] = auth_header[1]
    headers["Content-Type"] = "application/json"
    if is_stream:
        headers["Accept"] = "text/event-stream"

    url = f"{target_base}/{path}"
    if request.url.query:
        url += f"?{request.url.query}"

    client = httpx.AsyncClient(timeout=None)

    if is_stream:
        upstream_req = client.build_request(
            request.method, url, content=body, headers=headers
        )
        upstream_resp = await client.send(upstream_req, stream=True)

        async def gen():
            try:
                async for chunk in upstream_resp.aiter_raw():
                    yield chunk
            finally:
                await upstream_resp.aclose()
                await client.aclose()

        # Strip headers that conflict with chunked streaming.
        resp_headers = {
            k: v
            for k, v in upstream_resp.headers.items()
            if k.lower() not in {"content-length", "content-encoding", "transfer-encoding"}
        }
        return StreamingResponse(
            gen(),
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type", "text/event-stream"),
        )

    try:
        r = await client.request(request.method, url, content=body, headers=headers)
        return Response(
            content=r.content,
            status_code=r.status_code,
            media_type=r.headers.get("content-type", "application/json"),
        )
    except httpx.RequestError as exc:
        # If BAERO blew up mid-request, invalidate the cached health so the
        # next request re-probes and likely flips to the fallback.
        if use_baero and FALLBACK_KEY:
            _health_state["checked"] = None
        return JSONResponse(
            {"error": {"type": "upstream_error", "message": str(exc)}},
            status_code=502,
        )
    finally:
        await client.aclose()


if __name__ == "__main__":
    port = int(os.environ.get("BAERO_RELAY_PORT", "4000"))
    uvicorn.run(app, host="127.0.0.1", port=port)
