# Usage

Intel Hub runs unattended. You interact with it through a private Telegram chat with your bot; other services can read from it over the [internal API](./INTERNAL_API_CONTRACT.md).

**Output language:** core synthesis, Telegram messages, Markdown archives and `/ask` are in Simplified Chinese; offline morning and evening HTML briefings include a built-in Chinese/English toggle in the top-right masthead (`pipeline.html_bilingual_enabled`, default `true`).

## Schedule

All times are UK local time (`Europe/London`). Each time can be changed in [`config.yaml`](./CONFIGURATION.md#pipeline).

| Job | When | LLM budget | What it does |
| :--- | :--- | :--- | :--- |
| Collection | Every sweep (default hourly per source) | None | Fetches due sources in parallel (at most two minutes each), normalizes to plain text, deduplicates, stores in `raw_items`. |
| Background worker | Continuously | General pool | Triage scoring, then structured extraction of items above `triage_min_score`. Slows down inside configured peak windows. |
| Morning brief | Daily 07:15 | Reserved pool | Reports only new overnight developments across the four topics: one `morning_plan` call plans all topics against the previous day's issues, then each topic with stories is written as `M1…Mn`. Follow-ups are one line; a `major_turn` is written in full. Quiet topics show `暂无隔夜新增`, and quiet days may be short. Does not claim entries. |
| Evening digest | Daily 20:00 | Reserved pool | Picks the day's stories per topic without padding quiet topics. Deep stories (`E1…En`) get facts, perspectives and community reaction, backed by up to three web searches each; remaining stories go into a short "briefs" column. Repeats of yesterday evening with no newer facts are dropped, ordinary follow-ups stay one-line briefs, and same-event stories within the issue are merged. |
| Weekly review | Sunday 21:30 | Reserved pool | Connects the week's deep stories into storylines and reviews source quality. |
| Maintenance | Daily 02:15 | None | Backs up the database, then clears raw text older than `RAW_TEXT_RETENTION_DAYS` (metadata and dedup hashes are kept). |

If the service was down at the scheduled time, last evening's digest is still produced before the next morning brief is due, and the weekly review within 48 hours.

Briefings are sent as one self-contained `.html` file (fonts embedded, works offline) plus a short Telegram summary. With `html_briefing_enabled: false` they are sent as full-text messages instead. Evening deep stories can include photos chosen by the synthesis model (`html_evening_images_enabled`); the morning brief is always text-only. Markdown copies are archived under `INTEL_ARCHIVE_DIR`.

## Telegram commands

The bot only answers your own private chat (`TELEGRAM_CHAT_ID`).

| Command | LLM cost | Description |
| :--- | :--- | :--- |
| `<url>` or `/add <url> [topic]` | Queued | Fetch the page as plain text and queue it. `topic` is one of `headlines`, `politics`, `finance`, `tech_ai`. Reports a dedup hit if the item is already stored. |
| `/ask <question>` | Reserved pool | Answer from the archive with titles, dates and links. Uses web search according to `qa_web_mode`. |
| `/ask ! <question>` | Reserved pool | Same, but always runs a web search (if configured). |
| `/ask #<id> [question]` | Reserved pool | Ask about one stored item by id. |
| `/ask E3 [question]` / `/ask M2 [question]` | Reserved pool | Follow up on a story from the latest evening (`E…`) or morning (`M…`) brief. |
| `/digest` | None | Latest saved briefing. |
| `/digest am` / `/digest pm` | None | Latest morning or evening briefing. |
| `/digest <topic>` | None | Latest briefing filtered to one topic. |
| `/digest text [am\|pm]` | None | Latest briefing as plain text. |
| `/digest run [am\|pm]` | Reserved pool | Get a briefing now (default `pm`). Before the scheduled time this is a preview that does not affect the scheduled issue; afterwards it is the official issue if that is still missing. |
| `/cancel` | None | Stop running questions and page fetches. |
| `/entity <id> [days]` | None | Sentiment timeline of a canonical entity, e.g. `/entity NVDA 30` (default 30 days, max 180). |
| `/sources` | None | Last success time and circuit-breaker state of each source. |
| `/quota` | None | Today's (UTC) request and token use, and the state of the reserved budget. |
| `/status` | None | Queue depth by state, database size, last briefing. |
| `/help` | None | Command list. |

## Health and monitoring

```bash
docker compose exec intel-hub python -m src.healthcheck
```

The healthcheck passes when every component (collection, briefing, maintenance, worker, bot) has reported recently and `GET /api/v1/health` answers. The same command is the container's Docker `HEALTHCHECK`.

### Backups

A verified copy of the database is made every day in `backups/` next to the database: the last 7 days and one per week for 4 more weeks are kept, plus a copy from before each upgrade that changes stored data.

```bash
docker compose exec intel-hub python -m src.backup_cli list
docker compose exec intel-hub python -m src.backup_cli create

# Restore: stop the service first. The current database is kept next to the restored one.
docker compose stop intel-hub
docker compose run --rm intel-hub python -m src.backup_cli restore daily-2026-12-25.db
docker compose start intel-hub
```

The copies are on the same disk as the database. Copy `backups/` elsewhere if you want protection against disk failure.

### Alerts and statistics

If `OPS_NOTIFY_URL` is set, source failures past their threshold, repeated worker failures and briefing fallbacks are posted to that webhook (see [payload](./CONFIGURATION.md#alert-webhook)).

Repetition control keeps each event to at most one story per issue. A continuing story with new facts appears as a one-line follow-up (`↻ 跟进 [M7] … · 前情 12-18 晚 E6`), and a major turning point is marked `跟进 · 重大进展` with the earlier story reference. Each briefing run logs one structured `repetition run_key=… planned=… skipped=… follow_up=… major_turn=… stale_dropped=… in_run_merged=… planner_fallback=…` line plus one line per dropped or merged headline. After a week, inspect the trend with the read-only statistics script:

```bash
docker compose exec intel-hub python scripts/repeat_stats.py --days 7
```

Add `--explain` for the signals behind each repeat pair or `--json` for machine-readable output.

To review per-source adoption rates, multi-source aggregation ratios, per-topic enrichment hit rates and external link domains over a multi-day window, run the read-only source statistics script:

```bash
docker compose exec intel-hub python scripts/source_stats.py --days 14
```
