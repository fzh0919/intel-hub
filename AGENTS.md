# Intel Hub (Intelligence & Archive Hub) — AGENTS

> Hot-start SoT. Cold docs on demand: [`docs/INTERNAL_API_CONTRACT.md`](./docs/INTERNAL_API_CONTRACT.md) (`:8100` `/api/v1` contracts) and [`CHANGELOG.md`](./CHANGELOG.md).

## 1. System Laws (Inviolable)

1. **Pure-Text Boundary**: The primary LLM (`LLM_MODEL`) is treated as text-only. Every source (RSS, YouTube transcript, Reddit/HN thread, URL, edge push) MUST be normalized to plain text BEFORE entering `raw_items` or any LLM prompt. Evening HTML photos are a separate `photo_curate` multimodal call routed to `LLM_SYNTHESIS_MODEL`; candidate images exist only as ephemeral in-memory thumbnails for that call and NEVER enter `raw_items`, SQLite, or text-synthesis prompts.
2. **SQLite Write-Lock & Isolation**: Single SQLite DB (`data/intel_hub.db`, `WAL` + `busy_timeout`), serialized through a single async write lock. **NEVER** mount or write this DB from another container — sibling containers MUST consume data exclusively via internal HTTP `:8100` (`/api/v1/*`).
3. **Raw vs. Extracted Separation + Bi-Temporal Timestamps**: `raw_items` (original text + state machine) and `intel_entries` (LLM output + `model_name` + `prompt_version`) MUST remain separate tables. Store all timestamps as UTC epoch milliseconds, strictly separating `published_at_ms` (source publish time, Point-in-Time safe) from `ingested_at_ms` (ingest time); convert to `Europe/London` only for display and schedule boundaries.
4. **0-Token Canonical Dedup**: Every incoming item MUST pass deterministic deduplication (`canonical_url_hash` stripping UTM/tracking params & normalizing YouTube `video_id`, plus normalized `content_hash`) before entering the LLM queue.
5. **Decoupled 24H Pace & Cursor Briefings**: Collectors fetch hourly (0 tokens) into `raw_items`; a background worker drains the queue under a token-bucket Rate Limiter with **20% daily RPM/RPD/token budget hard-reserved** for the `07:15 UK` Morning Brief, the `20:00 UK` Evening Deep Digest, the Sunday weekly review, and Telegram `/ask`. The Evening Digest MUST use cursor/unassigned `digest_id` windows (idempotent via `digest_runs`), never a naive `NOW - 24h`; the Morning Brief reads a read-only rolling window and is idempotent per run key. Morning (`-am`) MUST NOT stamp `intel_entries.digest_id`; Evening (`-pm`) claims entries.
6. **Untrusted Content Isolation (Prompt Injection Defense)**: All external fetched text MUST be wrapped inside explicit delimiter tags (`<untrusted_content>...</untrusted_content>`) with **zero tool-execution permissions** and strict Pydantic JSON schema validation. Exception: `photo_curate` passes image captions and credits in plain tag delimiters; its output is still schema-validated.
7. **Outbound-Only Public Surface**: External interaction is **Telegram Long Polling ONLY** (zero public ports on router). Internal API `:8100` stays on the Docker network (shared with sibling containers via an override file), with an optional private LAN/VPN IP bind for edge pushers, always guarded by split Bearer tokens (`INTEL_INGEST_TOKEN` vs. `INTEL_READ_TOKEN`).
8. **DB Continuity**: Production `data/intel_hub.db` uses idempotent migrations only (`CREATE TABLE IF NOT EXISTS` / `_ensure_columns`); NEVER drop tables or wipe prod DB.

## 2. Module Map (`L0`–`L5` Architecture)

> Current: `v0.4.0` (9-table SQLite, 4 topics, offline HTML briefings + evening-only `photo_curate` WebP photos; morning stays text-only).

| Layer | `src/` Path | Role |
| :--- | :--- | :--- |
| **L0** | `config.py`, `version.py`, `redaction.py`, `common/` | Config, `.env` validation, URL/text canonicalization, shared DTOs & visual schemas |
| **L1** | `storage/db/`, `storage/markdown_archive.py` | Locked `sqlite3` `WAL` + `FTS5` repos (`asyncio.Lock` writes, `mode=ro` reads), atomic Markdown & HTML archive writer |
| **L2** | `collectors/` | Pure-text collectors (`bs4 html.parser`, `http_safe` SSRF protection) & per-source circuit breaker (`source_health`) |
| **L3** | `engine/` | 0-token dedup, UTC-midnight RPM/RPD token bucket (20% reserve), entity alias normalization, `FTS5` + `LIKE` retrieval |
| **L4** | `pipeline/` | LLM client (+ `LLM_SYNTHESIS_MODEL` override), triage/extract/briefing/weekly funnel, enrichment, `/ask` QA, worker, HTML/font/photo pipeline |
| **L5** | `bot/`, `api/`, `scheduler.py`, `ops_notifier.py`, `healthcheck.py`, `main.py` | Telegram Long Polling bot, `:8100` `aiohttp.web` API, UK-time scheduler, `ops-notify`, healthcheck & reverse shutdown |

## 3. Setup, Verification & Run

```bash
# Python 3.12 (pinned in .python-version) with uv
uv venv --python 3.12.13
uv pip install -r requirements.txt

# Offline verification gates (all MUST exit 0 before declaring done)
# Use the venv interpreter: .venv/bin/python, or .venv\Scripts\python.exe on Windows
python -m compileall -q src tests
python -m unittest discover -s tests -p "test_*.py"
python scripts/audit_arch.py
```

```bash
# Run: copy the templates, fill them in, start
cp .env.example .env
cp config.example.yaml config.yaml
docker compose up -d --build
docker compose exec intel-hub python -m src.healthcheck
```

- Prepend user-visible or contract changes to [`CHANGELOG.md`](./CHANGELOG.md).
- Container name: `intel-hub` (internal `:8100`, Telegram Long Polling).
- Per-deployment files (`.env`, `config.yaml`, `docker-compose.override.yml`) are git-ignored; change the `*.example` templates when you add a setting.

## 4. Security Redlines

- **LLM Egress**: `LLM_BASE_URL` MUST use `https://`, MUST NOT contain userinfo, and MUST use a hostname rather than a raw IP address.
- **Split Auth Tokens**: `INTEL_INGEST_TOKEN` (write-only for `/api/v1/ingest*`) and `INTEL_READ_TOKEN` (read-only for `/api/v1/intel*`, `/api/v1/entities/*`, `/api/v1/digests/*`) MUST NEVER be merged into a single all-purpose token, and MUST be compared in constant time (`hmac.compare_digest`).
- **Secret Hygiene**: Never print `api_key`, `token`, or `.env` contents in logs, alerts, or replies; redact via `src/redaction.py`.
- **Agent Bans**: NEVER run `git push` or deployment scripts without explicit user action. NEVER read `.env`, `data/`, or `*.db*` files directly.

## 5. Architecture & Anti-Decay Rules

| Layer | Allowed Dependencies | Forbidden |
| :--- | :--- | :--- |
| **L0** | stdlib / third-party | `L1–L5` |
| **L1** | `L0` | `L2–L5` |
| **L2** | `L0`, optional `L1` health repo | `L3–L5` |
| **L3** | `L0–L1` | `L2`, `L4`, `L5` |
| **L4** | `L0–L3` | `L5` (`bot/`, `api/`, `scheduler`) |
| **L5** | `L0–L4` | Direct SQL in `bot/` or `api/`; business/LLM logic in route handlers |

- **Size & Lifecycle**: File soft cap `450` / hard cap `600` LOC; function soft cap `60` LOC; nesting `<=3`. Every `httpx.AsyncClient` / background `asyncio.Task` owner MUST expose `async def close()`, invoked in reverse startup order in `src/main.py` (stop scheduler/bot/API -> drain/cancel worker -> close HTTP clients -> close SQLite).
- **Zero-Silent-Failure**: Never swallow exceptions on DB writes, schema parsing, or source failures; log + increment `source_health` / `ops_events` and notify `ops-notify` on threshold breach.
