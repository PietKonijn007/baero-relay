# BAERO LLM proxy relay

Tiny local FastAPI relay that injects the required `user` JSON body field
into requests for the NetApp BAERO LiteLLM proxy. Use it when an OpenAI-
compatible client (e.g. Cline) can set custom headers but cannot inject
extra body parameters.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Run

Set credentials and start the relay (defaults to port 4000):

```bash
export NETAPP_USER=your-netapp-id
export BAERO_KEY=sk-your-baero-key
export BAERO_UPSTREAM=https://llm-proxy-api.baero.openeng.netapp.com
.venv/bin/python baero_relay.py
```

Or use the launcher (creates the venv on first run):

```bash
BAERO_KEY=sk-your-baero-key ./run.sh
```

## Point Cline at it

In Cline's OpenAI Compatible provider settings:

- Base URL: `http://localhost:4000/v1`
- API Key: anything non-empty (the relay supplies the real key)
- Custom Headers: none needed

## Verify

```bash
curl http://localhost:4000/v1/models \
  -H "Authorization: Bearer ignored"
```

You should get a JSON model list back from the upstream proxy.

## Claude Code with Anthropic fallback

The relay can fall back to the public Anthropic API when BAERO is unreachable
(e.g. VPN is off). Drop a profile like `.env.claude-code`:

```
NETAPP_USER=your-netapp-id
BAERO_KEY=sk-...your-baero-key...
BAERO_UPSTREAM=https://llm-proxy-api.baero.openeng.netapp.com
BAERO_RELAY_PORT=4002
BAERO_STRIP_FIELDS=temperature

FALLBACK_ANTHROPIC_KEY=sk-ant-...
FALLBACK_ANTHROPIC_URL=https://api.anthropic.com
```

Run it: `./run.sh .env.claude-code` (or load `com.user.baero-relay-cc.plist`).

Then point Claude Code at it:

```bash
export ANTHROPIC_BASE_URL=http://localhost:4002
export ANTHROPIC_AUTH_TOKEN=ignored   # relay supplies the real key
claude
```

On each request the relay probes `BAERO_UPSTREAM` (default `/v1/models`,
2 s timeout, cached for 30 s). When it answers, traffic goes to BAERO with
`user` injection and field stripping. When it does not, traffic goes to
`FALLBACK_ANTHROPIC_URL` with `x-api-key: $FALLBACK_ANTHROPIC_KEY` and the
body left untouched. Check the active target with:

```bash
curl -s http://localhost:4002/__health | jq .
```

## Run as a background service

The bundled `.plist` files use a `/Users/YOUR-USERNAME` placeholder, so
substitute your own home directory when installing them:

```bash
sed "s|/Users/YOUR-USERNAME|$HOME|g" com.user.baero-relay-cc.plist \
  > ~/Library/LaunchAgents/com.user.baero-relay-cc.plist
launchctl load ~/Library/LaunchAgents/com.user.baero-relay-cc.plist
```

This assumes the repo lives at `~/Code/baero-relay`; adjust the path if not.

## Notes

- Confirm `BAERO_UPSTREAM` is the actual API host. The Streamlit UI at
  `llm-proxy-web.baero.openeng.netapp.com` is not the API. If
  `llm-proxy-api...` does not resolve, check the BAERO docs for the
  correct API host.
- Streaming (`stream: true`) is forwarded chunk-by-chunk so token-by-token
  UIs work.
- The relay overwrites any `user` field in the body with `NETAPP_USER`
  (BAERO path only; the fallback path leaves the body untouched).
- Fallback is only enabled when `FALLBACK_ANTHROPIC_KEY` is set. Without
  it the relay behaves exactly as before.
