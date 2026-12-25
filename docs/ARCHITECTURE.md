# Architecture

Intel Hub is a single Python 3.12 `asyncio` process in one container, with one SQLite database. This page covers how it is layered, what it stores, how the LLM budget is spent, how it degrades, and how it defends itself. The reasons behind the main choices are recorded as [ADRs](./adr/).

## Layers

Code under `src/` is split into six layers. A layer may import only from the layers listed as allowed; [`scripts/audit_arch.py`](../scripts/audit_arch.py) enforces this with an AST check, along with file and function size limits and a ban on silently swallowed exceptions. CI runs it on every push to `main` and every pull request ([ADR 0005](./adr/0005-machine-checkable-guardrails-for-ai-code.md)).

| Layer | Paths | Role | May import |
| :--- | :--- | :--- | :--- |
| L0 | `config.py`, `version.py`, `redaction.py`, `common/` | Settings validation, URL and text canonicalization, shared schemas | stdlib, third-party |
| L1 | `storage/db/`, `storage/backup.py`, `storage/markdown_archive.py` | SQLite repositories, migrations, backups, Markdown and HTML archive writer | L0 |
| L2 | `collectors/` | Plain-text collectors, SSRF-safe HTTP transport, per-source circuit breaker | L0, L1 health repo |
| L3 | `engine/` | Deduplication, rate limiter and budget, entity normalization, events, reader preferences, retrieval | L0–L1 |
| L4 | `pipeline/` | LLM client, triage and extraction, briefings, weekly review, `/ask`, enrichment, HTML rendering | L0–L3 |
| L5 | `bot/`, `api/`, `scheduler.py`, `briefing_service.py`, `briefing_preview.py`, `breaking_alerts.py`, `source_registry.py`, `liveness.py`, `doctor.py`, `dry_run.py`, `backup_cli.py`, `ops_notifier.py`, `healthcheck.py`, `main.py` | Telegram bot, internal HTTP API, scheduler, alerts, wiring | L0–L4; no SQL in `bot/` or `api/`, no business logic in route handlers |

## Data flow

1. **Collect (0 tokens).** The scheduler runs a collection sweep; due sources are fetched in parallel (six hosts at a time, one request chain per host, two minutes per source) and each item is stored as soon as it is ready. A feed's ETag is saved only after all its items are stored. URLs from Telegram (`/add`) and `POST /api/v1/ingest` take the same path.
2. **Deduplicate (0 tokens).** An item is dropped if its canonical URL hash (tracking parameters removed, YouTube URLs reduced to the video id) or its normalized content hash already exists. New items enter `raw_items` as `PENDING`.
3. **Triage and extract (general budget).** The worker scores each item from 1 to 10. Items below `triage_min_score` become `REJECTED`; the rest become `TRIAGED` and are then extracted into a structured entry with summary, stance and normalized entities (`EXTRACTED`). Repeated failures end in `FAILED`.
4. **Brief (reserved budget).** Morning, evening and weekly jobs read extracted entries through a cursor, not a "last 24 hours" query (see below), and write stories, Markdown and HTML.
5. **Serve.** `/ask` and the read API query the archive with SQLite FTS5 plus a `LIKE` fallback, on reader threads. Questions that name a period search only that period.

## Editor desk

With `pipeline.editor_desk: on`, the morning and evening briefings choose stories in [`pipeline/desk_flow.py`](../src/pipeline/desk_flow.py). The scoring and picking rules are pure code in [`engine/ranking.py`](../src/engine/ranking.py), with no model call and no storage. The model is called in two places: [`pipeline/editor_desk.py`](../src/pipeline/editor_desk.py) (stage `editor_desk`) and [`pipeline/desk_plan.py`](../src/pipeline/desk_plan.py) (the follow-up check).

1. **Candidates.** The reports of the briefing's look-back window, at most 72 hours old, are trimmed to 300. Reports scoring 9 or more are always kept.
2. **Merge and rate.** One call groups the reports into events across languages and sections, and rates each event. Code checks the answer. If important reports are missing, one more small call places them; any still missing become events of their own. Code then scores, discounts and orders the events.
3. **Shortlist and follow-up check.** Code keeps the top 35 events. One more call compares them with earlier issues (`digest_select` in the evening, `morning_plan` in the morning). Without its answer, code applies its own rules to the same data.
4. **Pick.** Code picks the stories by the briefing's rules and hands them to the existing writers. A failed merge or rating call makes the briefing use the old selection path.

Stories chosen by the desk keep their rating in `enrichment_stats.desk`.

## Data model

One SQLite file in WAL mode with `busy_timeout`. All writes go through a single async lock; reads use separate read-only connections. Timestamps are stored as UTC epoch milliseconds and converted to the configured `time_zone` only for display and schedule boundaries. Schema changes are additive only (`CREATE TABLE IF NOT EXISTS`, add missing columns); tables are never dropped. Data repairs are numbered steps in `storage/db/migrations.py`, tracked by `PRAGMA user_version` and preceded by a backup.

| Table | Holds |
| :--- | :--- |
| `raw_items` | Original plain text and its state machine. Both `published_at_ms` (source time) and `ingested_at_ms` (arrival time), plus dedup hashes. Raw text is cleared after the retention period (at least 90 days for entries used in an evening digest); the row stays. |
| `intel_entries` | LLM extraction output, tagged with `model_name` and `prompt_version`, and the `digest_id` of the evening digest that used it. |
| `intel_fts` | FTS5 full-text index over entries. |
| `item_entities` | Normalized entities (`TICKER`, `COMPANY`, `MACRO`, `TECH`, `TOPIC`) per entry, with sentiment. |
| `events`, `event_entries` | Reports of the same event, grouped by rules, and the entries that belong to each. |
| `text_fingerprints` | SimHash of each text, to find reprints. |
| `digest_runs` | One row per briefing run key (`YYYY-MM-DD-am` / `-pm`), for idempotency and resend. |
| `digest_stories` | Stories (`M1…`, `E1…`) with facts, perspectives, community text, web sources, tier (`deep` / `brief`), and follow-up metadata (`follow_up_of`, `major_turn`). |
| `weekly_reviews` | Weekly reviews with their structured content, so that the next one can check their outlook. |
| `preferences`, `story_votes` | What the reader follows and mutes, and their ratings. |
| `source_health` | Per-source last success, consecutive failures and cooldown (circuit breaker). |
| `http_validators` | ETag and Last-Modified per feed. |
| `app_state` | Small persistent values, such as the last handled Telegram update. |
| `llm_usage_logs` | Per-call requests and tokens by stage, used for the daily budget and `/quota`. |
| `llm_usage_daily` | Totals per day, stage and model, which stay when old per-call rows are deleted. |

**Cursor briefings and repetition control.** The evening digest picks from entries whose `digest_id` is still unassigned (bounded by `evening_candidate_max_age_hours`) and claims the ones it uses, so a late or re-run digest neither skips nor repeats items. The morning brief reads only unclaimed entries without claiming them, plans across all topics with memory of the last 14 days of issues, and reports only new overnight developments; same-event stories within an issue are deduplicated by a strict matcher in `common/story_match.py` ([ADR 0006](./adr/0006-story-identity-and-repetition.md)). A run key that already exists in `digest_runs` is not synthesized again. See [ADR 0003](./adr/0003-raw-vs-extracted-and-bitemporal.md).

**Events.** After extraction, `engine/event_linker.py` attaches an entry to an event when headline and entities match the strict rule within 72 hours and neither a number nor a direction (`加息`/`降息`) contradicts it. Near-identical texts are found by SimHash and confirmed by overlap; they reuse the original extraction. Unclear pairs stay apart. `engine/event_pool.py` offers briefings one candidate per event when `event_merging` is `on`.

**Evidence.** `pipeline/evidence.py` runs after writing. It compares numbers with the source texts (`common/numbers.py`) and counts independent publishers. The model cannot set a label. See [ADR 0007](./adr/0007-events-and-evidence.md).

**Preferences.** `engine/preferences.py` wraps the entry repository for briefings and adds a rank next to the stored score. Follows, mutes and ratings therefore change the order of candidates, never the archive. See [ADR 0008](./adr/0008-preferences-topics-and-backup-endpoint.md).

**Drafts.** `pipeline/drafts.py` keeps the plan, web evidence and finished stories of an uncommitted issue in `app_state`, so that a retry writes only what is missing. Parts whose plan was not saved, such as those of a rule-based fallback plan, are dropped, because the retry may choose other stories.

## Topics and time

`common/topics.py` and `common/issue_clock.py` hold the configured sections, time zone and briefing times. `AppConfig.activate()` sets them once at startup; prompts, rendering, commands and the API read them from there.

## Scheduling

`scheduler.py` runs collection, briefings and maintenance as three independent loops, so none can block another. The bot and the scheduler share one `BriefingService`, which owns the briefing lock, the pipeline parameters and delivery. A manual run before the due time goes through read-only wrappers (`briefing_preview.py`) and therefore cannot claim entries or occupy the scheduled issue. Every loop, the worker and the bot report to `liveness.py`; the healthcheck fails if any of them goes silent for longer than its own limit.

## LLM budget

[`src/engine/rate_limiter.py`](../src/engine/rate_limiter.py) puts every LLM call through two gates ([ADR 0001](./adr/0001-zero-token-collection-and-budgeted-llm.md)):

- **Rate:** a token bucket at `LLM_MAX_RPM`. When both kinds of call are waiting, reserved stages go first.
- **Daily budget:** request and token budgets reset at UTC midnight. General stages (`triage`, `extract*`) may use only `1 − LLM_RESERVED_BUDGET_RATIO` of the day. Reserved stages (`morning_brief`, `morning_plan`, `editor_desk`, `digest_*`, `weekly_meta`, `qa`, `photo_curate`, `html_translate`) may use the whole budget, and `/ask` stops short of a floor kept for the scheduled digest.

Optional peak windows (`llm_peak_windows_utc`) slow the worker down further. An upstream `429` with a long `Retry-After` puts the whole limiter into a cooldown (capped at one hour).

**Endpoints.** `pipeline/llm_endpoints.py` chooses between the main and the backup endpoint. The limiter counts both against one budget. Optional stages such as translation and photos never cause a switch.

## Degradation

| Missing or failing | Behaviour |
| :--- | :--- |
| `TAVILY_API_KEYS` empty | Web search is disabled. `/ask` answers from the archive only; evening stories use extracted content without web verification. |
| All Tavily keys exhausted | Same as above until the next month. |
| `OPS_NOTIFY_URL` empty | Alerts are not sent (logged only). |
| `html_evening_images_enabled: false`, or the synthesis model cannot read images | Evening HTML has no photos. |
| `html_briefing_enabled: false` | Briefings are sent as Telegram text messages. |
| Reddit or GitHub credentials empty | Anonymous access with lower rate limits. |
| A source keeps failing | Its circuit breaker puts it in cooldown; other sources continue; an alert is sent past the threshold. |
| LLM story selection fails in the evening | Rule-based fallback: deterministic deep stories plus rule-only short items, with an alert. |
| Morning cross-topic planner fails | Deterministic fallback drops stale repeats against yesterday's evening issue, merges cross-topic matches by topic priority, and uses the per-topic writer where an empty story list is allowed; the run is flagged `planner_fallback` and alerts through the operations webhook. |
| Morning topic writer fails | Only that topic degrades to a deterministic rendering from the plan (headline hint plus entry summaries) and is reported as degraded; old candidates are never re-inserted. |
| HTML translation fails or times out (240 s cap, less if the synthesis phase is nearly spent) | The Chinese briefing ships as usual. The affected story or visual block is hidden in the English view, which shows a notice and the source links; no Chinese text is mixed into it. No cooldown is started. |
| The provider refuses one request (HTTP 400) | Only that item fails; after five refusals in a row everything pauses for five minutes. |
| The main LLM endpoint keeps failing | The backup endpoint takes over if one is configured; the main one is tried again every five minutes. Without a backup, briefings are retried and drafts keep finished stories. |
| Daily budget exhausted | Background work stops until UTC midnight; reserved stages keep their share. |

## Security model

| Threat | Mechanism | Where |
| :--- | :--- | :--- |
| SSRF through a fetched URL or redirect | Resolve the host and connect only to globally routable IPs (private, loopback, link-local, CGNAT `100.64.0.0/10`, multicast and unspecified rejected), checked at connect time; ports 80/443 only; text MIME types only; 2 MiB body cap (the evening photo fetcher accepts image MIME types with its own size cap, `pipeline/photo_fetcher.py`); at most 3 redirects, each re-validated | `collectors/http_safe.py` |
| Prompt injection in fetched text | All external text is wrapped in `<untrusted_content id="<nonce>">`; literal delimiter tags in the content are neutralized; the LLM has no tools; outputs are parsed as JSON and validated with strict Pydantic schemas | `common/text_norm.py`, `pipeline/prompts.py`, `pipeline/llm_client.py`, `pipeline/photo_curator.py` |
| Exposed inbound surface | Telegram long polling only; the API is exposed on the container network, optionally on one private address; the bot only answers one user's private chat | `bot/`, `docker-compose*.yml` |
| Token misuse | Separate ingest and read tokens, both ≥ 32 characters and different, compared with `hmac.compare_digest` | `api/auth.py`, `config.py` |
| Credential or traffic leak to the LLM endpoint | Endpoints must be HTTPS, without userinfo, with a hostname. Plain HTTP only with `LLM_ALLOW_PRIVATE_HTTP`, and only to private addresses | `config.py` |
| Secrets in logs or alerts | Known secrets, bearer tokens, Telegram bot URLs and key-like query parameters are masked | `redaction.py` |
| Container privileges | Runs as unprivileged user `app` (UID/GID `10001`); `docker-compose.yml` drops all Linux capabilities (`cap_drop: [ALL]`) and sets `no-new-privileges:true`; the application writes only to `/app/data` and `/tmp`, while `/app` code and fonts are read-only to it | `Dockerfile`, `docker-compose.yml` |

See [ADR 0002](./adr/0002-treat-fetched-content-as-hostile.md) and [ADR 0004](./adr/0004-outbound-only-public-surface.md).

## Lifecycle

Every component that owns an HTTP client or background task exposes `async def close()`. On `SIGTERM` or `SIGINT`, [`src/main.py`](../src/main.py) closes them in reverse start order: API server → bot → scheduler → worker → collectors → web search → LLM client → Telegram client → alert notifier → database. A failing step is logged and the remaining steps still run.
