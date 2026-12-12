# ADR 0004: Outbound-only public surface

- **Status:** accepted
- **Date:** 2026-12-06

## Context

Intel Hub runs on a small always-on machine at home. It needs a user interface (Telegram), a way for other local services to read the archive, and a way for edge devices to push text in. None of that should require opening a port on the router.

## Considered Options

1. **Telegram delivery:** a public webhook endpoint, or long polling (outbound only). The operator's deployment rules ban public webhooks for all bots.
2. **Internal HTTP server:** `aiohttp.web` in the same event loop (few dependencies, native asyncio), or FastAPI with uvicorn (automatic OpenAPI and validation, heavier). Recorded in the first blueprint.
3. **Sharing data with other services:** mount the SQLite file into other containers, or serve it over HTTP only.
4. **LLM egress check (revisited for the public release):** keep a built-in allowlist of provider hostnames, or drop it and validate the URL shape only.

## Decision

- **Telegram long polling only** (option 1); the bot answers only one user's private chat.
- **`aiohttp.web`** for the internal API (option 2), running in the same process.
- **HTTP only for other services** (option 3): the database is never mounted elsewhere. The API listens on the container network; an override file can attach it to a shared Docker network or bind it to one private LAN/VPN address, never `0.0.0.0` on a public host.
- **Split bearer tokens:** a write-only ingest token and a read-only query token, at least 32 characters, required to differ, compared with `hmac.compare_digest`. A wrong-scope token gets `403`.
- **LLM egress** (option 4): the allowlist was dropped for the public release, because a general-purpose project has no "official" hostnames to list. `LLM_BASE_URL` must still be HTTPS, without credentials, with a hostname rather than an IP. This is a looser check than an allowlist, not an equivalent one.

## Consequences

- Nothing listens on the public internet; the router needs no port forwarding.
- Telegram messages arrive with polling latency (seconds) instead of push.
- Other services depend on an HTTP contract ([`INTERNAL_API_CONTRACT.md`](../INTERNAL_API_CONTRACT.md)) instead of the schema, so the schema can change underneath.
- Pointing `LLM_BASE_URL` at a trustworthy endpoint is the operator's responsibility.
