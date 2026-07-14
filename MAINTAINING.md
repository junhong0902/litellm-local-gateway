# Maintaining this repo

Notes for the maintainer (future me).

## Provenance of the two mirrored files

Two files here are **copies** taken from a separate, private production stack:

| File | Source of truth |
|---|---|
| `config.yaml` | private gateway repo's `compose/{dev,prod}/litellm-config.yaml` |
| `callbacks/subscription_fallback.py` | private gateway repo's `compose/callbacks/subscription_fallback.py` |

There is **no automated sync** — this repo was seeded with a one-time copy. If the private
stack's routing or callback logic changes, re-copy the relevant file here by hand and commit.

When you do, keep the local adaptations intact (they only live in this repo):

- `config.yaml` — identical routing to prod; only the surrounding compose differs.
- `docker-compose.yml` — the only intentional deltas from prod:
  - Postgres uses a **named docker volume** (`pgdata`) instead of a host path.
  - **No Caddy / external `gateway-edge` network** — a single default compose network.
  - LiteLLM is published directly on **`localhost:4000`** (prod maps 4001/4002 behind Caddy).

## Bumping the LiteLLM version

Pinned in `docker-compose.yml` as `ghcr.io/berriai/litellm-database:vX.Y.Z`. The callback's
mechanism assumptions were verified against a specific LiteLLM version upstream; if you bump
the image, re-verify that `subscription_fallback.py` still behaves (OAuth passthrough +
exhaustion classification) before tagging a release.

## Releasing

This repo has no build step. A "release" is just a tagged commit. Keep `README.md` accurate
to the shipped `config.yaml`/`docker-compose.yml` and you're done.
