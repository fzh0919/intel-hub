# Changelog

All notable changes to Intel Hub are documented here, newest first. From `0.4.0` on, every release has a full entry; earlier versions are summarized in the [timeline](#before-040) below.

## [Unreleased]

## [0.9.2] - 2026-12-25

The briefings can now weigh all news against each other: which story matters most, which reports are the same story, and what you have already read. This is off until you set `pipeline.editor_desk: on`; no other upgrade step is needed.

### Added

- Optional editor desk, `pipeline.editor_desk: on` (default `off`; `off` keeps the old selection unchanged). One model call merges reports of the same event across languages and sections, and rates each event: its effect on the world, on your region (only if `pipeline.ranking.reader_region` is set), on your interests (only if `interests` is set), and whether it is new. Code scores, orders and picks the stories; the model never does. See [ADR 0009](docs/adr/0009-editor-desk-and-ranking.md).
- Ranking discounts: older reports count less (24 to 48 hours at 0.8, 48 to 72 hours at 0.6), claims, opinions and rumours count less than facts, and the third and later events of one theme count less. Big news is not discounted by theme repetition.
- `pipeline.ranking` sets the reader region, the interests and the weight of each rating. An empty region or empty interests leaves that rating out, and the other weights are scaled to add up to 100.
- `/story` shows a rating line for stories chosen by the desk: score, the four ratings, any discount and whether the news is major.
- If the desk call fails or leaves out more than a fifth of the candidates, the briefing uses the old selection path.
- With the desk on, a story that an earlier issue reported is left out unless something new happened since.
- In the evening digest, every report of a printed event is marked as used, so it is not offered again.
- `lean: left | center | right` labels a source. A story with at least two labelled outlets shows how many of each reported it, e.g. `多源印证（4 家） · 左 2 · 中 1 · 右 1`, and says in one sentence where left and right outlets really differ. The label never affects which stories are selected.
- Sources in German, French, Spanish, Italian, Japanese, Korean and traditional Chinese: the number check now reads `1,5 Milliarden`, `12 000 personnes`, `1兆5000億円`, `2割` or `3만명`. Before, true statements based on such sources were removed.
- `outlet_note` says who is behind a source, e.g. `官方媒体`, and is shown next to a story's evidence. It never affects which stories are selected.
- The number check reads Russian notation: `1,5 млрд`, `12 тыс.`, `0,5 п.п.`, `25 базисных пунктов` or `два миллиона`.
- `morning_source_soft_cap` (default `4`): one busy source no longer fills the morning candidates of a topic. If there is nothing else, it gets free places up to twice the cap.

### Changed

- The morning brief chooses from 20 candidates per topic instead of 12.
- One source gets at most twice `morning_source_soft_cap` / `evening_source_soft_cap` candidates per topic, even if places stay free.

### Fixed

- The number check still removed true statements when a source spelled a number out in several words: `one and a half million`, `five hundred thousand`, `two and a half percent`, `one hundred and twenty-five basis points`.

## [0.9.1] - 2026-12-25

The first release since 0.5.1. It contains everything listed under 0.6.0 to 0.9.0 below; read the upgrade notes of 0.9.0 first.

### Fixed

- An evening or morning briefing that was interrupted while running on its fallback plan could, on the retry, print one story's text and links under another story. Parts saved without their plan are now dropped.
- The number check removed true statements when a source wrote the number another way: `25-basis-point`, `quarter-point`, `12 points`, `two dozen`, `half a million`, `a trillion`, `seven in ten`, `a fifth`, `5pc`. Centuries (`20 世纪 60 年代`) and words such as `27 成员国` are no longer taken for quantities.
- `python -m src.doctor` reported a working model as broken when `LLM_SESSION_HEADER` is set.

## [0.9.0] - 2026-12-25 (released as part of 0.9.1)

A release about you: what you follow, when you read, which sections you get, and what to do when something breaks.

### Added

- `/follow` a company, person, keyword or section; `/mute` one for 7 days, 30 days or for good; rate stories as `有用` or `没用`. Followed items move up and say why. Every issue keeps at least three important stories you do not follow, and a muted event of 9 points or more still gets one line. `/settings` shows and undoes all of it.
- Breaking alerts, off by default: 9 points or more, two independent publishers, and either followed or a headline. At most three a day, none between 22:30 and 07:30.
- `time_zone` and `topics` (1 to 8 sections with your own names and scopes) in `config.yaml`.
- HTML edition: opens from a short view, with `全部展开`, previous and next, a button that copies the item's command, and links that open the item in the bot. It prints in full, follows the system's dark mode and works from the keyboard.
- Weekly review with sources for every claim, a check of last week's outlook (right, wrong or still open), an HTML edition and resumable delivery.
- A backup model endpoint (`LLM_FALLBACK_*`) that takes over while the main one keeps failing, and local models over `http://` on private addresses (`LLM_ALLOW_PRIVATE_HTTP`).
- `python -m src.main --dry-run am|pm|weekly` writes a briefing without sending it. `python -m src.doctor` checks settings, model, Telegram, storage and sources, and says how to fix what is wrong.
- API: entries, briefings, stories, events, weekly reviews, source health and usage, page by page. [`docs/openapi.json`](docs/openapi.json) is generated from the code and checked in CI.

### Changed

- `/status` answers in sentences: whether everything works, and otherwise what is wrong and what to do.
- During a Telegram outage the bot polls at growing intervals (up to 30 seconds) and logs the 1st, 2nd, 4th, 8th… failure instead of every one.
- Schedule settings no longer need the `_uk` suffix; the old names still work.

### Upgrade

- Delete an old `topics:` list of plain names (`- headlines`) from `config.yaml` before you start: earlier versions ignored it, 0.9.0 refuses it. The four built-in sections stay.
- Otherwise no manual step: a 0.5.1 database and `config.yaml` start as they are, and 0.5.1 can open the database again.
- Schedules stay at UK time until you set `time_zone`. When you change it, change the hours too if the briefing should arrive at the same moment.
- Weekly reviews stored before this release have no outlook to check, so the first new one skips that part.

## [0.8.0] - 2026-12-25 (released as part of 0.9.1)

A content release: fewer repeats, and every story says what it rests on.

### Added

- Evidence labels, set by code: `多源印证（N 家）` (independent publishers), `单一来源`, `仅社区讨论` or `未复核` (the model failed and a stored summary is shown). Reprints and discussion threads do not count as sources. They replace the fixed heading `核实事实`.
- Every checkable number in a briefing is looked up in its sources, across notations (`3.5 亿` and `$347.8 million`, `50 个基点` and `0.5%`). A statement whose number no source contains is removed; if nothing else would remain it is marked `（数字未能核对）`.
- `30 秒速览` at the top of each briefing: the three leading stories in one sentence each.
- Storylines: stories continue reports of the last 14 days instead of only the day before, and the `故事线` button (`/line`) lists how a story developed.
- Reports of the same event are grouped. An entry shows the other reports, `这条不是同一件事` separates a wrong match, and `/status` counts both. Briefings use the groups only with `event_merging: on`; the default `shadow` lets you check them first.
- An evening with nothing worth reporting says why instead of being filled up.
- `scripts/compare_extractors.py` compares article extraction on saved pages.

### Changed

- Items are scored eight per request; whatever the model skips or gets wrong is scored alone. A reprint reuses the extraction of the original.
- Articles are read with trafilatura, so menus and teasers no longer reach the model. `article_extractor: builtin` restores the old extraction.
- Answers resolve references against the archive: an unknown one is shown as `（出处无法核对）` instead of disappearing, and an answer without any says so. When the evidence does not settle a question, the answer gives a conclusion, its basis and what was not found. One event takes at most two of the places in an answer.
- An interrupted briefing continues from its finished stories for up to three hours.
- The text behind entries used in a briefing is kept for 90 days. Everything else still follows `RAW_TEXT_RETENTION_DAYS`.

### Upgrade

- New tables and one new column are added on first start; stored rows do not change, and 0.7.0 can open the database again.
- After a few days with `event_merging: shadow`, look at some groups in `/entry`, then set `on`.
- New dependency: trafilatura (Apache-2.0) with lxml.

## [0.7.0] - 2026-12-25 (released as part of 0.9.1)

An interaction release: reading, asking, finding old news and managing sources no longer need typed commands.

### Added

- Plain text is a question. A follow-up such as `那对股价呢？` keeps the subject for 30 minutes, also across a restart; replying to a message asks about that message; `/new` starts over.
- Buttons below every briefing open an item's facts, viewpoints and sources without a model call. They stay tied to their own issue.
- `/today` (latest day, by topic), `/find` (archive search by keyword, topic and period, with pages), `/weekly`, and a Telegram command menu.
- `12-18 晚 E6` or `昨晚 E3` refers to an item of a past issue.
- `/sources` manages sources: send a site, feed, YouTube channel or subreddit, look at samples, pick a topic. Sources can be tested, switched off and on, and removed when they were added in the chat.
- `scripts/eval_retrieval.py` measures archive search on a set of questions; a small sample runs in CI.

### Changed

- Questions naming a day, week, month or range are answered from that period only: `昨天`, `上周五`, `过去两周`, `12 月 1 日到 7 日`.
- `qa_web_mode` defaults to `auto`: a web search runs when the archive has too little, and the `联网再查` button runs one on demand. An explicit `always` in your `config.yaml` is kept.
- Slow requests show what is happening (archive, web, writing).
- Archive searches run on two reader threads, so a search over a large archive no longer holds up the bot, the API or a briefing.
- `/entity` accepts names with spaces.

### Fixed

- `昨天有什么大事` found nothing, and questions worded differently from the archive found nothing when no phrase matched exactly.

### Upgrade

- No migration. Source changes made in the chat are stored in the database and applied on top of `config.yaml`, which is never rewritten.

## [0.6.0] - 2026-12-25 (released as part of 0.9.1)

A reliability release: briefings arrive on time, nothing that was collected gets lost, and the bot answers while it works.

### Added

- Missed issues are caught up after downtime: last evening's digest before the next morning brief is due, and the weekly review within 48 hours.
- `/cancel` stops running questions and page fetches. Slow requests are acknowledged within about a second and up to two run side by side; quick commands answer immediately in the meantime.
- Daily verified database backups (7 daily, 4 weekly) in `backups/` next to the database, and `python -m src.backup_cli list|create|restore`.
- Numbered data migrations (`PRAGMA user_version`). A copy of the database is kept before an upgrade changes existing rows.
- CI runs ruff and mypy on the whole source tree, builds the image and checks that it starts, backs up and stops cleanly. Dependencies are installed from the hashed `requirements.lock`.

### Changed

- Collection, briefings and maintenance run in separate loops. A hanging source no longer delays a briefing, and the healthcheck reports a stall in any single component.
- `/digest run` before the scheduled time sends a **preview**: it is marked as such, is stored under `archives/preview/`, and no longer replaces the scheduled issue. After the scheduled time it produces the official issue if that is still missing.
- Sources are fetched in parallel (six hosts at a time, one request chain per host) with a limit of two minutes each. Items are stored as they arrive, so a timeout keeps what was already fetched.
- Triage takes links you sent first, then the newest news. News still waiting after 72 hours is dropped instead of building an endless backlog.
- `GET /api/v1/digests/latest` returns documented fields only. File paths and delivery bookkeeping are gone; `issue_date` and `edition` are new.

### Fixed

- A feed's ETag was remembered before its items were stored, so an item that failed once was never offered again. ETags are now saved after storage and survive restarts.
- Chinese pages in GBK/GB18030 were stored as garbled text. Encodings are now read from headers, page metadata or the content; unreadable pages are rejected.
- Entity ids dropped Chinese characters, merging names such as `腾讯AI` and `百度AI` into `AI`, and multi-word entities could not be looked up. Existing rows are repaired on upgrade.
- One request refused by the model provider paused the whole pipeline for five minutes. Only the affected item fails now; repeated refusals still pause it.
- Requests repeated after a rejected parameter were missing from the usage log, and providers that omit `usage` counted as zero tokens.
- The weekly review received its stories newest first while being told they were chronological, and could miss the start of the week.
- Telegram rate limits (HTTP 429) are waited out, a failed part of a long message stops the rest, and a restart no longer repeats the last command.
- Publication times in the future are treated as estimates.

### Upgrade

- No manual migration. The first start copies the database to `backups/` and repairs entity ids; allow free disk space of about 1.2 times the database size.
- Recommended: set `pipeline.max_sources_per_sweep: 0`. The old staggering is no longer needed.
- API clients that read `archive_path` or `telegram_chunks_json` from `/digests/latest` must stop doing so.
- Rolling back to 0.5.1 works with the same database.

## [0.5.1] - 2026-12-21

### Added

- Read-only multi-day observation script `scripts/source_stats.py` (`--db`, `--days`, `--config`) for the per-source funnel with adoption rate, aggregation distribution for `am` / `pm_deep` / `pm_brief`, `pm_deep` enrichment buckets split by topic (including HN hit rate), top external link domains and the share of `facts_web` links matching a local original domain.

### Changed

- Evening and morning web enrichment exclude a static list of social and low-quality domains (`facebook.com`, `linkedin.com`, `youtube.com`, `youtu.be`, `tiktok.com`, `instagram.com`, `x.com`, `twitter.com`, `threads.net`, `tavily.com`, `mlq.ai`, `pinterest.com`) from `facts_web`, `expert_web` and morning headline verification; `community_web` is unchanged.

### Fixed

- Hacker News Algolia community enrichment now uses the shared stopword/content-term tokenizer, requires a title match of at least two content terms against the original query (all terms for two-term queries), inspects at most the first two candidates, and retries once with two core terms after a successful search with no guard-passing hit; HTTP failures never trigger the retry.

## [0.5.0] - 2026-12-19

### Added

- Story repetition control for morning and evening briefings (see [ADR 0006](./docs/adr/0006-story-identity-and-repetition.md)): each event appears at most once per issue across topics, the morning brief plans across all topics with memory of the previous day's issues and reports only new overnight developments, and continuing stories can be marked as one-line follow-ups or `major_turn` updates.
- Morning brief story planning stage `morning_plan` on the synthesis model and reserved budget, plus a deterministic fallback (flagged `planner_fallback`) with operations alerting when planning fails.
- New `digest_stories` columns `follow_up_of` and `major_turn` (additive idempotent migration).
- New settings: `pipeline.morning_max_total_stories` (default `16`), `pipeline.evening_candidate_max_age_hours` (default `72`).
- Read-only observation script `scripts/repeat_stats.py` for in-issue repeats, cross-issue repeat classification, trends (`--days`), `--explain` signals and `--json` output. Each briefing run also logs one structured `repetition` line and one line per dropped or merged headline.
- HTML briefings show one-line follow-ups, a major-turn tag with the prior story reference, and `暂无隔夜新增` for empty morning topics; new UI strings are included in the embedded font subset.

### Changed

- `pipeline.evening_stories_per_topic_min` default is now `0`: evening briefings no longer pad quiet topics to a per-topic minimum (upper limits are unchanged).
- Morning brief candidates exclude entries already claimed by an evening digest; the evening candidate pool drops entries older than `evening_candidate_max_age_hours`.
- Evening selection prompt now receives yesterday evening's stories (200-character facts plus entities), can mark `follow_up_of` and `major_turn`, and stale repeats are dropped deterministically before top-up. Ordinary follow-ups stay in the brief tier and are never upgraded.
- In-issue deduplication merges stories that describe the same event within one issue. Deterministic matching is precision-first: same `storyline_key`, or at least one shared non-generic entity with headline similarity of at least `0.6`; medium overlaps are left to the LLM planner and selection calls.
- If every morning topic writer fails with a transient error, the run raises and the scheduler retries (unchanged from `0.4.x`); partial writer failures degrade only the affected topic from the plan.

### Fixed

- The evening selection prompt and dossier morning context now read the morning story body from `facts_text` (falling back to `brief`/`overview`), so the evening digest can see morning stories.

### Upgrade

- No manual migration: the two new `digest_stories` columns are added on start-up.
- If your `config.yaml` sets `pipeline.evening_stories_per_topic_min: 1`, set it to `0` (or remove it) to drop per-topic padding.
- Optional: add `pipeline.morning_max_total_stories` and `pipeline.evening_candidate_max_age_hours` to override the defaults (see `config.example.yaml`).
- After a few days, review repetition with `docker compose exec intel-hub python scripts/repeat_stats.py --days 7`.

## [0.4.2] - 2026-12-16

### Added

- Morning and evening HTML briefings have a Chinese/English toggle in the masthead. Story text, visual blocks, photo captions and page labels switch offline; the choice is remembered in the browser. Telegram messages, Markdown archives and the database stay Chinese.
- New setting `pipeline.html_bilingual_enabled` (default `true`). Translation is a separate `html_translate` stage on `LLM_MODEL`, drawing on the reserved budget: roughly one extra call per evening deep story plus one per topic for morning items and evening briefs. Set it to `false` for no extra calls.
- Translation fails open and never mixes Chinese into the English view: an untranslated story shows its code, topic, source links and a notice in English; a visual block or caption that fails the number, ordering or language checks is hidden in English; and if nothing is translated the file is rendered without the toggle. The Chinese view is unaffected. The translation stage is capped at 240 seconds, and failed translation calls never start the shared LLM cooldown.

## [0.4.1] - 2026-12-13

### Security

- Raised `Pillow` requirement to `>=13.0,<14.0` (resolves Dependabot advisories affecting Pillow `<=12.3.0`, including `CVE-2026-112403`, `CVE-2026-112900` and `CVE-2026-112398`).
- Restricted `PIL.Image.open` in `src/pipeline/photo_fetcher.py` to an explicit format allowlist (`JPEG`, `PNG`, `WEBP`).
- The container now runs as an unprivileged user (`app`, UID/GID `10001`) instead of `root`; `docker-compose.yml` adds `cap_drop: [ALL]` and `security_opt: [no-new-privileges:true]`.

### Added

- `.github/dependabot.yml` for weekly automated `pip` and `github-actions` update pull requests.

### Changed

- `AGENTS.md` is no longer published. The 0.4.0 version stays available at the `v0.4.0` tag; the mechanical rules are still enforced by `scripts/audit_arch.py`.

### Upgrading from 0.4.0

1. Stop the running `0.4.0` container first so it cannot write new root-owned files while ownership changes: `docker compose down`.
2. On the host, hand ownership of `./data` to UID/GID `10001` once: `sudo chown -R 10001:10001 ./data` (and ensure `config.yaml` is readable by that user, e.g. `chmod 644 config.yaml`).
3. Rebuild and start: `docker compose up -d --build`, then `docker compose exec intel-hub python -m src.healthcheck`.

## [0.4.0] - 2026-12-12

First public release. The code was made provider-neutral and every per-deployment setting moved into templates.

### Breaking

- **LLM variables renamed.** Use `LLM_API_KEY`, `LLM_BASE_URL` and `LLM_MODEL` (all required, no defaults) and the optional `LLM_SYNTHESIS_MODEL`. The previous vendor-named variables are no longer read.
- **Built-in LLM host allowlist removed**, together with its opt-in variable. `LLM_BASE_URL` must still use `https://`, must not contain credentials, and must use a hostname, not a raw IP address (now with no override). This is a looser check than an allowlist; see [ADR 0004](./docs/adr/0004-outbound-only-public-surface.md).
- **Tavily keys in one variable.** `TAVILY_API_KEYS` takes any number of comma-separated keys; the two single-key variables are no longer read.
- **`config.yaml` is no longer tracked.** Copy [`config.example.yaml`](./config.example.yaml) to `config.yaml`. Startup now fails if the file is missing, or is a directory (which Docker creates when a bind source does not exist), instead of running with empty defaults.
- **Compose runs standalone.** `docker-compose.yml` no longer requires an external network. To share the API with other containers or a private address, copy [`docker-compose.override.example.yml`](./docker-compose.override.example.yml) to `docker-compose.override.yml`.

### Added

- `LLM_SESSION_HEADER`: optional header name that carries a per-task id (`intel-hub-<stage>-<12 hex>`) on every LLM request, for relays that use one. Validated as a bare header name at startup.
- `config.example.yaml` with a neutral starter set of three mainstream feeds per topic; the tests validate this file so it stays loadable.
- `docker-compose.override.example.yml` for joining a shared network or binding one private IP.
- CI: `compileall`, the offline test suite and the architecture gate on every push to `main` and every pull request, on the Python version in `.python-version`.
- A test that keeps the version in `pyproject.toml` equal to `src/version.py`.
- Public documentation: this changelog in English, [`docs/`](./docs/) guides, [ADRs](./docs/adr/), [`SECURITY.md`](./SECURITY.md), MIT [`LICENSE`](./LICENSE).
- Community files: [`CONTRIBUTING.md`](./CONTRIBUTING.md), [`CODE_OF_CONDUCT.md`](./CODE_OF_CONDUCT.md) (Contributor Covenant 2.1), issue and pull request templates; package metadata (license, authors, project links) in `pyproject.toml`.

### Known limitations

- The container still runs as root; a non-root user is planned for `0.4.1` (see [`SECURITY.md`](./SECURITY.md)).

### Changed

- One version source (`src/version.py`); one User-Agent string `intel-hub/<version>` for all collectors.
- `pyproject.toml` dependencies match `requirements.txt`; `requires-python` is `>=3.12,<3.13` (the Docker image and `.python-version` still pin `3.12.13`).
- The LLM client and all user-facing text say "LLM" instead of naming a vendor or model.
- `config.yaml` is mounted with `create_host_path: false`, meant to stop Compose from creating a directory in its place. Some Compose releases ignore this option ([docker/compose#13602](https://github.com/docker/compose/issues/13602)); the application's own startup check is the reliable guard.
- `AGENTS.md` rewritten for public use, with the same laws and layer rules.

### Fixed

- An unset `pipeline.prompt_version` labelled new rows `v1` while the prompts are at `v3`; the default is now the real prompt version.
- `youtube-transcript-api` minimum raised to `1.0`; the YouTube collector uses the 1.x API.

### Removed

- The unused `topics` key from the config model (an existing `topics:` key is ignored).
- The Chinese developer and user guides, replaced by the English documents in `docs/`.

### Upgrading from 0.3.x

1. In `.env`, add the `LLM_*` variables and `TAVILY_API_KEYS`. Old variables are ignored, so you can keep them until the new version runs.
2. Back up `config.yaml` **before** pulling: the commit that stops tracking it deletes it from existing checkouts. Restore it afterwards as an untracked file.
3. If the container joined an external network, move that into `docker-compose.override.yml`.
4. `docker compose up -d --build`, then `docker compose exec intel-hub python -m src.healthcheck`.

## Before 0.4.0

These versions were developed privately; their history was not published. Dates are from the original commits.

| Version | Date | Highlights |
| :--- | :--- | :--- |
| 0.3.1 | 2026-12-09 | Evening digest split into floating deep stories (guaranteed minimum per topic) and a short "briefs" column; photos for deep stories chosen by a vision-capable model; rule-based fallback when story selection fails; full serif font for the offline HTML. |
| 0.3.0 | 2026-12-08 | Self-contained offline HTML briefings with subsetted embedded fonts, sent as a Telegram document; `/digest text` and resend. |
| 0.2.3 | 2026-12-07 | Scoring recalibrated (prompts `v3`); Hacker News comments as community context for evening stories; fairer allocation of source links per story. |
| 0.2.2 | 2026-12-07 | Larger evening candidate pool; `digest_eligible` to keep signal-only sources out of daily briefings; retired unused topics; read-only funnel statistics script. |
| 0.2.1 | 2026-12-07 | Morning brief clusters stories across sources from full text, with looser length limits and a retry-or-degrade policy. |
| 0.2.0 | 2026-12-06 | Editorial briefing engine: four topics, 07:15 morning brief, 20:00 evening deep digest with web verification, Sunday weekly review, story-aware `/ask`. |
| 0.1.4 | 2026-12-06 | Reliability, security and retrieval hardening: atomic dedup, safer redirects, idempotent extraction, tighter architecture gate. |
| 0.1.3 | 2026-12-06 | Time anchor in prompts; real-time web search for `/ask`; delivery and lifecycle fixes. |
| 0.1.2 | 2026-12-06 | More technology sources; staggered per-source collection; peak-window worker pacing. |
| 0.1.1 | 2026-12-06 | Readable Chinese output and paginated `/ask`; RSS hardening and `/sources` diagnostics. |
| 0.1.0 | 2026-12-06 | First working version: L0–L5 layers, SQLite WAL + FTS5, SSRF-safe collectors, LLM funnel with reserved budget, internal API, Telegram bot, scheduler, offline tests and architecture gate. |
