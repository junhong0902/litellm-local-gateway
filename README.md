# litellm-local-gateway

A self-contained [LiteLLM](https://github.com/BerriAI/litellm) gateway you can run on your
own machine with Docker. It routes friendly **logical model names** (`opus`, `deepseek`,
`gpt-terra`, …) to the real providers (Anthropic, DeepSeek, OpenAI), so tools like
**Claude Code** talk to one endpoint — `http://localhost:4000` — and you switch models by
name instead of juggling provider SDKs and keys.

No AWS, no Caddy, no cloud anything. Just Docker Compose + your provider API keys.

---

## The problem this solves

If you have a **Claude Max subscription** *and* a pay-as-you-go API key, you hit an annoying
wall: Claude Code bills to one or the other, and when your subscription quota runs out
mid-session, you either get cut off or you've been quietly burning API dollars the whole
time. And if you also want to reach cheaper models (DeepSeek) or a different provider
(OpenAI) from the same session, you're stuck editing environment variables and juggling a
different key and wire format for each.

**The headline feature: subscription-first billing with automatic failover.**

This gateway lets Claude Code **fully use your Claude Max subscription first, then fall back
to API billing only when the subscription quota is exhausted** — transparently, with no
user-visible error. When the subscription hits its rate limit (HTTP 429), the router
silently chains to the next option:

- `opus-sub` (Claude Max subscription) → `gpt-terra` (OpenAI, cheaper) → `opus` (Anthropic API key)
- `fable-sub` (Claude Max subscription) → `gpt-sol` (OpenAI) → `fable` (Anthropic API key)

You get the full value of the subscription you're already paying for, and only spend
pay-as-you-go credit when you've actually run out — you never notice the switch.

**Plus: one endpoint in front of every provider.** Point Claude Code at a single base URL
and key; the gateway maps a **logical model name** to the right provider, wire format, and
credentials. So you also get:

- **Name-based model switching** — `deepseek` for cheap bulk turns, `opus` for heavy
  reasoning, `gpt-terra`/`gpt-sol` for OpenAI — all through the same endpoint, no env-var
  juggling.
- **Transparent prompt caching** — the gateway forwards Anthropic's `cache_control`
  breakpoints untouched, so the prompt caching Claude Code already does keeps working
  through the proxy, on both the subscription and API-billed legs. (Verified by the
  deployed stack's smoke tests — a proxy that mangled the request would silently kill your
  cache hits; this one doesn't.)
- **A local, private, reproducible setup** — the same routing a production deployment uses,
  running entirely on your machine with `docker compose up`. No cloud dependencies.

---

## Contents

```
litellm-local-gateway/
├── README.md                     # this file
├── LICENSE                       # MIT
├── MAINTAINING.md                # notes for keeping the config in sync
├── docker-compose.yml            # litellm + postgres
├── config.yaml                   # model routing (logical name -> provider)
├── callbacks/
│   └── subscription_fallback.py  # Claude Max subscription OAuth passthrough (Path B)
├── .env.example                  # copy to .env, fill in keys
└── .gitignore
```

---

## Prerequisites

- **Docker** and **Docker Compose** (`docker compose version` should work — Docker Desktop or a recent Docker Engine).
- At least one **provider API key** (Anthropic, DeepSeek, and/or OpenAI).
- ~2 GB free RAM (LiteLLM + Postgres).

---

## Setup

1. **Configure environment:**

   ```bash
   cp .env.example .env
   ```

   Edit `.env` and set:
   - `LITELLM_MASTER_KEY` — any secret string (e.g. `sk-local-master-123`). This is your
     admin key.
   - `POSTGRES_PASSWORD` — any password, **and** put the same value into `DATABASE_URL`
     (replace its `REPLACE_ME`).
   - The **provider keys you plan to use** (`ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY`,
     `OPENAI_API_KEY`). You only need keys for the routes you actually call.

2. **Start the gateway:**

   ```bash
   docker compose up -d
   ```

   First run pulls the images and initializes Postgres (a few seconds). Check it's up:

   ```bash
   docker compose ps
   docker compose logs -f litellm   # Ctrl-C to stop tailing
   ```

3. **Verify it responds** (uses your master key):

   ```bash
   curl -sS http://localhost:4000/v1/models \
     -H "Authorization: Bearer $LITELLM_MASTER_KEY" | head
   ```

   You should see a JSON list including `opus`, `deepseek`, `gpt-terra`, etc.

---

## Environment variables

| Variable | Required | Purpose |
|---|---|---|
| `LITELLM_MASTER_KEY` | **Yes** | Admin key. Mints virtual keys and is a valid bearer token for model calls. |
| `POSTGRES_PASSWORD` | **Yes** | Password for the bundled Postgres. Must match the one embedded in `DATABASE_URL`. |
| `DATABASE_URL` | **Yes** (defaulted) | Connection string to the bundled Postgres. Leave as-is except for the password. |
| `ANTHROPIC_API_KEY` | For Anthropic routes | Backs `opus`, `fable`, and the API-billed fallback of `opus-sub`/`fable-sub`. |
| `DEEPSEEK_API_KEY` | For DeepSeek routes | Backs `deepseek`, `deepseek-flash`. |
| `OPENAI_API_KEY` | For OpenAI routes | Backs `gpt-terra`, `gpt-sol`. |

---

## Mint a virtual key (recommended)

The master key works for model calls, but it's cleaner to mint a scoped **virtual key** for
day-to-day use:

```bash
curl -sS http://localhost:4000/key/generate \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H "Content-Type: application/json" \
  -d '{"models": ["opus", "fable", "deepseek", "deepseek-flash", "gpt-terra", "gpt-sol"]}'
```

The response includes a `"key": "sk-..."` — save it. Use it wherever a key is needed below.
(You can also just use `LITELLM_MASTER_KEY` if you'd rather skip this.)

---

## Use with Claude Code

Point Claude Code at the gateway with environment variables. There are two ways to run it.

### Path A — API-key billing (default, simplest)

Every call bills to whatever provider key backs the model, using your gateway key as the
bearer token.

```bash
export ANTHROPIC_BASE_URL=http://localhost:4000
export ANTHROPIC_AUTH_TOKEN=sk-...        # your minted virtual key (or LITELLM_MASTER_KEY)
export ANTHROPIC_MODEL=opus               # or: deepseek, fable, gpt-terra, ...

# Map Claude Code's internal model tiers to gateway logical names, so background/
# internal calls resolve to real routes:
export ANTHROPIC_DEFAULT_OPUS_MODEL=opus
export ANTHROPIC_DEFAULT_SONNET_MODEL=deepseek
export ANTHROPIC_DEFAULT_HAIKU_MODEL=deepseek-flash

claude
```

Change `ANTHROPIC_MODEL` any time to route the main session to a different model
(`deepseek` for cheap work, `opus` for heavy reasoning, etc.).

### Path B — Claude Max subscription billing (advanced, `opus-sub`)

This routes `opus-sub`/`fable-sub` through your **Claude Max subscription** instead of an
API key, by forwarding Claude Code's own OAuth login upstream. On subscription exhaustion
(HTTP 429) it transparently falls back to `gpt-terra` and then API-billed `opus`.

Requires an active Claude Max subscription.

1. **Log in** to your Max subscription (one-time until the token expires):

   ```bash
   claude /login          # choose the Claude Max subscription account
   ```

2. **Launch** — note the two-credential split: the gateway is authenticated with your key
   via a custom header, while `Authorization` is left free for Claude Code's OAuth token to
   pass through to Anthropic:

   ```bash
   export ANTHROPIC_BASE_URL=http://localhost:4000
   unset ANTHROPIC_AUTH_TOKEN ANTHROPIC_API_KEY   # let OAuth ride the Authorization header
   export ANTHROPIC_CUSTOM_HEADERS="x-litellm-api-key: sk-..."  # your gateway key

   export ANTHROPIC_MODEL=opus-sub
   export ANTHROPIC_DEFAULT_OPUS_MODEL=opus-sub
   export ANTHROPIC_DEFAULT_SONNET_MODEL=deepseek
   export ANTHROPIC_DEFAULT_HAIKU_MODEL=deepseek-flash

   claude
   ```

**How auth splits in Path B:**

| Header | Carries | Purpose |
|---|---|---|
| `x-litellm-api-key` | your gateway key | Authenticates to the local gateway |
| `Authorization: Bearer sk-ant-oat...` | Claude Code's OAuth login | Bills `opus-sub` to your Max subscription |

If you see an auth error telling you to re-run `claude /login`, your OAuth token expired —
log in again.

---

## Model routing

| Logical name | Provider | Billing | Fallback on 429 |
|---|---|---|---|
| `deepseek` | DeepSeek (Anthropic wire format) | API key | — |
| `deepseek-flash` | DeepSeek (Anthropic wire format) | API key | — |
| `opus` | Anthropic | API key | — |
| `fable` | Anthropic | API key | — |
| `opus-sub` | Anthropic | Claude Max subscription | `gpt-terra`, then `opus` |
| `fable-sub` | Anthropic | Claude Max subscription | `gpt-sol`, then `fable` |
| `gpt-terra` | OpenAI | API key | — |
| `gpt-sol` | OpenAI | API key | — |

Provider model IDs (e.g. `claude-opus-4-8`, `deepseek-v4-pro`, `gpt-5.6-terra`) live in
`config.yaml` — edit there to point a logical name at a different underlying model.

---

## Quick test (curl)

```bash
curl -sS http://localhost:4000/v1/chat/completions \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "deepseek", "messages": [{"role": "user", "content": "say hi"}]}'
```

---

## Teardown

```bash
docker compose down        # stop and remove containers (Postgres data is kept)
docker compose down -v     # also delete the Postgres volume (wipes spend logs + virtual keys)
```

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `litellm` container restarts / exits | Bad `DATABASE_URL` (password mismatch) or missing required env | Ensure `DATABASE_URL` password matches `POSTGRES_PASSWORD`; check `docker compose logs litellm`. |
| `401` on every call | Missing/wrong bearer key | Use `LITELLM_MASTER_KEY` or a minted virtual key. |
| A model returns a provider auth error | That provider's key isn't set in `.env` | Add the relevant `*_API_KEY` and `docker compose up -d` again. |
| Path B keeps billing API dollars | Max subscription quota exhausted (429 → transparent fallback) | Expected — wait for the quota window to reset, or accept API billing. |
| Port 4000 already in use | Something else is on 4000 | Change the left side of `"4000:4000"` in `docker-compose.yml` (e.g. `"4010:4000"`) and point `ANTHROPIC_BASE_URL` there. |
