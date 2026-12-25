# Configuration Reference

Intel Hub reads two files at startup:

| File | Holds | Template | Validated by |
| :--- | :--- | :--- | :--- |
| `.env` | Secrets, endpoints, budgets, paths | [`.env.example`](../.env.example) | `EnvSettings` in [`src/config.py`](../src/config.py) |
| `config.yaml` | Pipeline tuning, sources, entity aliases | [`config.example.yaml`](../config.example.yaml) | `AppConfig` in [`src/config.py`](../src/config.py) |

Both are git-ignored. Validation is fail-closed: an invalid value stops the process at startup instead of running with a silent default.

```bash
cp .env.example .env
cp config.example.yaml config.yaml
```

`config.yaml` must be a regular file. If it is missing, startup fails with a hint to copy the template. If it is a directory (Docker creates one when a bind-mount source does not exist), startup fails with a hint to delete it first. The bundled `docker-compose.yml` also sets `create_host_path: false` on that mount, which is meant to make Compose refuse to create the directory. Treat that as best effort: some Compose releases ignore it (see [docker/compose#13602](https://github.com/docker/compose/issues/13602)). The application check above is what reliably stops startup.

---

## 1. `.env`

### LLM

| Variable | Required | Default | Notes |
| :--- | :---: | :--- | :--- |
| `LLM_API_KEY` | Yes | — | At least 8 characters; placeholder values such as `your_…` are rejected. |
| `LLM_BASE_URL` | Yes | — | Base URL of an OpenAI-compatible API, e.g. `https://api.example.com/v1`. Must use `https://` and a hostname, not a raw IP address, unless it is a [local model](#local-models). Must not contain `user:pass@`. A trailing `/` is removed. |
| `LLM_MODEL` | Yes | — | Model for the background worker (triage and extraction) and HTML bilingual translation. |
| `LLM_SYNTHESIS_MODEL` | No | `LLM_MODEL` | Model for briefings, the weekly review and `/ask`. Must accept image input if evening photos are enabled. |
| `LLM_SESSION_HEADER` | No | empty (off) | If set, every request carries this HTTP header with a per-task id `intel-hub-<stage>-<12 hex>`. Some relays use such a header for caching or tracing. Must be a bare header name (`A–Z`, `a–z`, `0–9`, `-`). |
| `LLM_FALLBACK_BASE_URL`, `LLM_FALLBACK_API_KEY`, `LLM_FALLBACK_MODEL` | No | empty (off) | A backup endpoint. Set all three or none. |
| `LLM_FALLBACK_SYNTHESIS_MODEL` | No | `LLM_FALLBACK_MODEL` | Model for briefings on the backup endpoint. |
| `LLM_ALLOW_PRIVATE_HTTP` | No | `false` | Accept `http://` and raw IPs for private addresses and names without a dot, such as containers. Public addresses always need HTTPS. |

**Backup endpoint.** When all three attempts of a call fail on the main endpoint, that call and the following ones go to the backup. After five minutes one call tries the main endpoint again. Each switch is reported to the alert webhook. Both endpoints share the daily budget.

#### Local models

For Ollama, vLLM or LM Studio on the same machine:

```bash
LLM_ALLOW_PRIVATE_HTTP=true
LLM_BASE_URL=http://host.docker.internal:11434/v1
LLM_API_KEY=local-model          # any text of 8 or more characters if the server needs no key
LLM_MODEL=your-model
```

On Linux, `host.docker.internal` needs `extra_hosts: ["host.docker.internal:host-gateway"]` in `docker-compose.override.yml`. The evening plan sends up to 110,000 characters at once, so the context window (`num_ctx` in Ollama) must be large enough for that.

**Endpoint compatibility.** Requests go to `POST {LLM_BASE_URL}/chat/completions` with `temperature: 0`, `max_tokens` and `response_format: {"type": "json_object"}`. The client adapts when the endpoint rejects some parameters:

- `response_format` / `json_object` rejected with HTTP 400 → retried without it (the output is still parsed and schema-validated);
- `max_tokens` rejected as too large → retried with a smaller value, which is then kept for that model;
- `reasoning_effort` rejected → retried without it, and not sent again.

`python -m src.doctor` sends each configured model one small request and explains the answer.

### Budget and rate limits

| Variable | Default | Range | Notes |
| :--- | :--- | :--- | :--- |
| `LLM_MAX_RPM` | `30` | 1–600 | Requests per minute (token bucket). |
| `LLM_DAILY_REQUEST_BUDGET` | `5000` | ≥ 10 | Requests per UTC day. |
| `LLM_DAILY_TOKEN_BUDGET` | `20000000` | ≥ 10 000 | Tokens per UTC day. |
| `LLM_RESERVED_BUDGET_RATIO` | `0.20` | 0.05–0.50 | Share of the daily budget that background processing can never use. It is kept for briefings, the weekly review and `/ask`. See [ADR 0001](./adr/0001-zero-token-collection-and-budgeted-llm.md). |

### Telegram

| Variable | Required | Notes |
| :--- | :---: | :--- |
| `TELEGRAM_BOT_TOKEN` | Yes | A dedicated bot token from @BotFather. Long polling only; no webhook. |
| `TELEGRAM_CHAT_ID` | Yes | Your numeric Telegram user id. The bot only answers messages whose chat id **and** sender id both equal this value, i.e. your private chat with the bot. |

### Internal API

| Variable | Required | Default | Notes |
| :--- | :---: | :--- | :--- |
| `INTEL_API_HOST` | No | `0.0.0.0` | Bind address **inside the container**. Exposure outside the container is controlled by Compose; see [`docker-compose.override.example.yml`](../docker-compose.override.example.yml). |
| `INTEL_API_PORT` | No | `8100` | |
| `INTEL_INGEST_TOKEN` | Yes | — | Write-only token for `/api/v1/ingest*`. At least 32 characters. |
| `INTEL_READ_TOKEN` | Yes | — | Read-only token for the query endpoints. At least 32 characters and different from the ingest token. |

Endpoints are described in [`INTERNAL_API_CONTRACT.md`](./INTERNAL_API_CONTRACT.md).

### Optional sources and web search

| Variable | Default | Notes |
| :--- | :--- | :--- |
| `REDDIT_USER_AGENT` | `intel-hub/<version>` | Reddit asks for a descriptive User-Agent with contact details, e.g. `intel-hub/0.9.1 (by /u/your_name)`. |
| `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET` | empty | Optional Reddit OAuth "script" app. Without it, Reddit is read anonymously with lower limits. |
| `GITHUB_TOKEN` | empty | Optional fine-grained token (public repositories, read-only) for the `github_rising` source. Without it, the anonymous GitHub API limit applies. |
| `TAVILY_API_KEYS` | empty | Comma-separated [Tavily](https://tavily.com) keys. Empty disables web search. Blank, duplicate and placeholder entries are dropped. |
| `TAVILY_MONTHLY_KEY_LIMIT` | `1000` | Monthly search credits **per key**. |

With several Tavily keys the client uses **least-used rotation across keys, skipping exhausted or invalid keys**: each search goes to the eligible key with the lowest count this month. A key is skipped for the rest of the month when it reaches the limit or the API reports its quota is exhausted (HTTP 432/433). Authentication errors (401/403), rate limiting and server errors move the search on to the next key. Whether rotating keys is allowed under your provider's terms is your decision.

### Alert webhook

| Variable | Default | Notes |
| :--- | :--- | :--- |
| `OPS_NOTIFY_URL` | empty (alerts off) | Endpoint that receives alerts as `POST` JSON. |
| `OPS_NOTIFY_TOKEN` | empty | Sent as `Authorization: Bearer <token>` when set. |

Payload:

```json
{
  "service": "intel-hub",
  "severity": "WARN",
  "message": "…",
  "cooldown_sec": 3600,
  "title": "…",
  "alert_key": "…"
}
```

`severity` is `INFO`, `WARN` or `CRITICAL`. `title` and `alert_key` are optional. Secrets are redacted from `message` and `title` before sending.

### Paths, retention and time zone

| Variable | Default | Notes |
| :--- | :--- | :--- |
| `TZ` | `Europe/London` | Affects container log timestamps only. Schedules follow [`time_zone`](#pipeline). |
| `INTEL_DB_PATH` | `data/intel_hub.db` | SQLite database (WAL mode). The template sets `/app/data/intel_hub.db` for the container. |
| `INTEL_ARCHIVE_DIR` | `data/archives` | Markdown and HTML briefing archive. |
| `INTEL_FONTS_DIR` | `assets/fonts` | Fonts prepared at image build time. |
| `INTEL_HEARTBEAT_PATH` | `/tmp/intel_hub.heartbeat` | Written by the scheduler and read by the healthcheck. |
| `INTEL_CONFIG_PATH` | `config.yaml` | Path to the YAML config. |
| `RAW_TEXT_RETENTION_DAYS` | `7` | After this many days the original text of finished items is cleared; metadata and dedup hashes are kept. Text behind entries used in an evening digest is kept for at least 90 days. |

---

## 2. `config.yaml`

### Topics

Topics are the sections of a briefing. Without a `topics` list you get `headlines`, `politics`, `finance` and `tech_ai`. With one, you get exactly the 1 to 8 topics you list, in that order:

```yaml
topics:
  - {key: headlines, label_zh: "全球头条", label_en: "Global Headlines", scope: "world headlines"}
  - {key: energy, label_zh: "能源", label_en: "Energy", scope: "oil, gas, power and climate policy", max_stories: 2}
```

| Key | Notes |
| :--- | :--- |
| `key` | 2–24 lowercase letters, digits or `_`. `headlines` must be present: it collects what fits nowhere else. |
| `label_zh`, `label_en` | Section titles. |
| `scope` | What belongs here, in a few words. The model sorts items by it, so be specific. |
| `max_stories` | Optional limit for this section (1–12). |

A source's `topic_hint` must be one of the topics (default `headlines`). Entries of a topic you remove stay in the archive but are no longer offered to briefings.

A list of plain names (`- headlines`), as in some `config.yaml` files from 0.5.1 and earlier, is refused at startup. Delete it to keep the built-in topics.

### `pipeline`

All keys are optional; defaults are shown. Times are local time in `time_zone`. Names ending in `_uk` from earlier releases still work.

**Schedule**

| Key | Default | Notes |
| :--- | :--- | :--- |
| `time_zone` | `Europe/London` | Any IANA name, such as `Europe/Paris`. Issue dates follow it too. |
| `morning_brief_enabled` | `true` | |
| `morning_brief_hour` / `_minute` | `7` / `15` | Morning brief. |
| `morning_window_hours` | `16` | How far back the morning brief looks (4–48). |
| `morning_max_total_stories` | `16` | Upper limit on stories in one morning brief (4–20). There is no lower limit; quiet days may be short. |
| `morning_source_soft_cap` | `4` | Soft cap on morning candidates from one source per topic (1–10). Places that stay free go to the same source, up to twice this number. |
| `daily_digest_hour` / `_minute` | `20` / `0` | Evening digest. |
| `weekly_review_weekday` | `6` | `0` = Monday … `6` = Sunday. |
| `weekly_review_hour` / `_minute` | `21` / `30` | |
| `prune_hour` / `_minute` | `2` / `15` | Daily maintenance (raw-text retention). |

**Collection and worker**

| Key | Default | Notes |
| :--- | :--- | :--- |
| `collection_interval_minutes` | `60` | Default poll interval for sources without `poll_interval_minutes`. |
| `collection_sweep_interval_minutes` | unset | How often a collection sweep runs; unset = `collection_interval_minutes`. A sweep only fetches sources that are due. |
| `max_sources_per_sweep` | `0` | Cap on sources fetched per sweep, to spread load; `0` = no cap. |
| `triage_min_score` | `6` | Items scoring below this (1–10) in triage are not extracted. |
| `digest_min_score` | `6` | Minimum score for an entry to be a briefing candidate. |
| `worker_poll_seconds` | `15` | Worker queue poll interval. |
| `article_extractor` | `auto` | `auto` reads web pages with trafilatura and falls back to the built-in extraction when it finds under 400 characters; `builtin` uses only the latter. Compare them with `scripts/compare_extractors.py`. |
| `triage_request_size` | `8` | Items scored per model request (1–10). Items the model skips are scored again one by one. |
| `event_merging` | `shadow` | `off`, `shadow` or `on`. `shadow` groups reports of the same event, reuses extractions for reprints and shows the groups in the bot, but does not change what briefings choose from. `on` also offers briefings one candidate per event. |
| `llm_peak_windows_utc` | `[]` | List of `{start_hour_utc, end_hour_utc, weekdays_only}` windows in which the worker slows down, for providers with peak pricing or tighter limits. |
| `worker_peak_poll_seconds` | `180` | Poll interval inside a peak window. |
| `worker_peak_extract_batch` / `worker_peak_triage_batch` | `2` / `4` | Batch sizes inside a peak window. |
| `worker_reasoning_effort` | unset | Optional `reasoning_effort` for worker calls (`none`, `minimal`, `low`, `medium`, `high`, `max`). Only some models accept it. |
| `synthesis_reasoning_effort` | unset | Same, for synthesis calls. |

**Briefings and `/ask`**

| Key | Default | Notes |
| :--- | :--- | :--- |
| `qa_web_mode` | `auto` | Web search for questions: `always`; `auto` (only when the archive returns fewer than 3 candidates, or the question asks for recent news and the newest candidate is over 12 hours old); `off`. Needs `TAVILY_API_KEYS`. |
| `morning_tavily_budget` | `6` | Max web searches per morning brief. |
| `evening_tavily_budget` | `44` | Max web searches per evening digest. |
| `evening_stories_per_topic_min` / `_max` | `0` / `3` | Deep stories per topic. `0` disables per-topic padding; quiet topics show the empty-topic state. `min` × number of topics must not exceed `evening_deep_max_total`. |
| `evening_deep_max_total` | `10` | Deep stories across all topics. |
| `evening_brief_per_topic_max` | `3` | Short items per topic in the evening "briefs" column. |
| `evening_max_total_stories` | `20` | Deep plus short items. |
| `evening_candidate_max_age_hours` | `72` | Evening candidate pool age limit in hours (12–168); older unassigned entries are skipped. |
| `evening_source_soft_cap` | `4` | Soft cap on candidates from one source per topic. Places that stay free go to the same source, up to twice this number. |
| `evening_candidate_pool_per_topic` | `40` | Candidate pool size per topic. |
| `evening_concurrency` | `3` | Parallel story writers. |
| `html_briefing_enabled` | `true` | Send briefings as a self-contained offline `.html` file; `false` sends full-text Telegram messages. |
| `html_embed_fonts` | `true` | Embed subsetted fonts in the HTML. |
| `html_bilingual_enabled` | `true` | Add a Chinese/English toggle to the HTML briefings. Translation runs after synthesis on `LLM_MODEL` from the reserved budget (one call per evening deep story, one per topic for morning items and evening briefs); anything that fails or runs out of time is shown in Chinese only, and the English view says the translation is unavailable. `false` makes no extra calls. |
| `html_evening_images_enabled` | `true` | Add photos to evening deep stories. Needs an image-capable `LLM_SYNTHESIS_MODEL`; `false` keeps the evening brief text-only. |
| `html_evening_max_photos` | `6` | 0–8. |
| `prompt_version` | `v3` | Recorded on every extracted entry. Change it only when you change the prompts. |

#### Editor desk (optional)

With `editor_desk: on`, one model call (stage `editor_desk`) groups the reports of one event and rates each event. Code scores, orders and picks the stories. The design is in [ADR 0009](./adr/0009-editor-desk-and-ranking.md); what the reader sees is in [Usage](./USAGE.md#editor-desk-optional).

| Key | Default | Notes |
| :--- | :--- | :--- |
| `editor_desk` | `off` | `on` or `off`. `off` keeps the old selection path. A failed desk call falls back to the old path for that run. |
| `ranking.reader_region` | `""` | Up to 80 characters, e.g. `Canada`. Empty leaves out the reader rating (`reader`). |
| `ranking.interests` | `""` | Up to 300 characters, e.g. `science, sport`. Empty leaves out the interest rating (`interest`). |
| `ranking.weights.world` | `35` | Weight of the effect on the world, 0–100. |
| `ranking.weights.reader` | `25` | Weight of the effect on the reader's region, 0–100. |
| `ranking.weights.interest` | `25` | Weight of the reader's interests, 0–100. |
| `ranking.weights.novelty` | `15` | Weight of new developments, 0–100. |

Only the proportions matter, and the four weights may not all be zero. When `reader_region` or `interests` is empty, that rating is left out and its weight is dropped; the other weights are scaled to add up to 100, so the score lines keep their meaning. For example, with the defaults and empty `interests`, the weights become world 46.7, reader 33.3, novelty 20 and interest 0. With both empty, world becomes 70 and novelty 30. With both set, the weights stay as written.

**Settings the desk does not use**

While `editor_desk: on`, the table below says which settings still apply to the stories the desk chooses. If the desk falls back to the old path for a run, all settings apply again on that run.

| Setting | With `editor_desk: on` |
| :--- | :--- |
| `evening_stories_per_topic_min` / `_max` | Ignored. |
| `evening_deep_max_total` | Ignored. Code allows 8 deep stories, or up to 10 when major news fills the rest, and at least 4 if enough stories qualify. |
| `evening_brief_per_topic_max` | Ignored. |
| `evening_max_total_stories` | Ignored. Code allows 18 stories in total, deep and short together. |
| `evening_candidate_pool_per_topic` | Ignored for selection. The desk reads up to 600 candidates per topic and keeps at most 300 in total. |
| `evening_source_soft_cap` | Ignored. |
| `morning_source_soft_cap` | Ignored. |
| `morning_max_total_stories` | Caps the total, but code never takes more than 14 stories. |
| `evening_candidate_max_age_hours`, `morning_window_hours` | Still set how far back the desk looks, but the desk never reads reports older than 72 hours. |
| `digest_min_score`, `topics[].max_stories` | Still apply. A section's `max_stories` caps that section in both briefings. |
| `morning_tavily_budget`, `evening_tavily_budget`, `evening_concurrency`, `html_*` | Still apply. They govern searching and writing, not selection. |

### `sources`

Every source needs a unique `source_id` and a `source_type`.

| Key | Applies to | Default | Notes |
| :--- | :--- | :--- | :--- |
| `source_type` | all | — | `rss`, `youtube`, `reddit`, `hn`, `github_rising`. |
| `enabled` | all | `true` | |
| `topic_hint` | all | `headlines` | One of the topics. |
| `digest_eligible` | all | `true` | `false` keeps the source out of morning/evening candidate pools; its items still reach the weekly review and `/ask`. |
| `lean` | all | unset | `left`, `center` or `right`: your label for the outlet. Shown next to a story's evidence; it never affects which stories are selected. Sources added in the chat have none. |
| `outlet_note` | all | unset | Who is behind the outlet, in your words, e.g. `官方媒体` (at most 20 characters). Shown next to a story's evidence; it never affects which stories are selected. |
| `poll_interval_minutes` | all | `collection_interval_minutes` | 5–10080. |
| `limit` | all | `15` | Items per fetch (1–50). |
| `url` | `rss` (required), `youtube`/`reddit` (alternative), `hn` | — | |
| `fetch_full_text` | `rss` | `false` | Fetch and extract the linked article instead of using the feed summary. |
| `channel_id` | `youtube` | — | Required unless `url` is set. Transcripts only. |
| `allow_metadata_fallback` | `youtube` | `false` | When no transcript exists, ingest the title and description instead (only if the description is at least 200 characters). |
| `subreddit` | `reddit` | — | Required unless `url` is set. |
| `min_age_minutes`, `min_comments`, `min_score` | `hn`, `reddit` | `45`, `10`, `30` | A thread is ingested once it is at least `min_age_minutes` old and has at least `min_comments` comments **or** `min_score` points. |
| `days_back`, `min_stars`, `language` | `github_rising` | `7`, `200`, unset | Repositories created in the last `days_back` days with at least `min_stars` stars, optionally filtered by language. |

See [`SOURCES.md`](./SOURCES.md) for guidance on choosing sources.

### `entity_aliases`

Maps a lower-cased alias to a canonical entity, so different spellings resolve to one id:

```yaml
entity_aliases:
  apple:
    entity_type: "TICKER"     # TICKER | COMPANY | MACRO | TECH | TOPIC
    canonical_id: "AAPL"
    display_name: "Apple"
```

Matching is case-insensitive. Aliases in Chinese are useful because the extraction output is in Chinese.
