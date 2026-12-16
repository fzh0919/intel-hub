# Usage

Intel Hub runs unattended. You interact with it through a private Telegram chat with your bot; other services can read from it over the [internal API](./INTERNAL_API_CONTRACT.md).

**Output language:** core synthesis, Telegram messages, Markdown archives and `/ask` are in Simplified Chinese; offline morning and evening HTML briefings include a built-in Chinese/English toggle in the top-right masthead (`pipeline.html_bilingual_enabled`, default `true`).

## Schedule

All times are UK local time (`Europe/London`). Each time can be changed in [`config.yaml`](./CONFIGURATION.md#pipeline).

| Job | When | LLM budget | What it does |
| :--- | :--- | :--- | :--- |
| Collection | Every sweep (default hourly per source) | None | Fetches due sources, normalizes to plain text, deduplicates, stores in `raw_items`. |
| Background worker | Continuously | General pool | Triage scoring, then structured extraction of items above `triage_min_score`. Slows down inside configured peak windows. |
| Morning brief | Daily 07:15 | Reserved pool | Quick overview of the last 16 hours across the four topics (stories `M1…Mn`). Does not claim entries, so the evening digest can still cover them. |
| Evening digest | Daily 20:00 | Reserved pool | Picks the day's stories per topic. Deep stories (`E1…En`) get facts, perspectives and community reaction, backed by up to three web searches each and Hacker News comments where relevant. Remaining stories go into a short "briefs" column. |
| Weekly review | Sunday 21:30 | Reserved pool | Connects the week's deep stories into storylines and reviews source quality. |
| Maintenance | Daily 02:15 | None | Clears raw text older than `RAW_TEXT_RETENTION_DAYS` (metadata and dedup hashes are kept). |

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
| `/digest run [am\|pm]` | Reserved pool | Run the morning or evening briefing now (default `pm`). |
| `/entity <id> [days]` | None | Sentiment timeline of a canonical entity, e.g. `/entity NVDA 30` (default 30 days, max 180). |
| `/sources` | None | Last success time and circuit-breaker state of each source. |
| `/quota` | None | Today's (UTC) request and token use, and the state of the reserved budget. |
| `/status` | None | Queue depth by state, database size, last briefing. |
| `/help` | None | Command list. |

## Health and monitoring

```bash
docker compose exec intel-hub python -m src.healthcheck
```

The healthcheck passes when the scheduler heartbeat file is fresh and `GET /api/v1/health` answers. The same command is the container's Docker `HEALTHCHECK`.

If `OPS_NOTIFY_URL` is set, source failures past their threshold, repeated worker failures and briefing fallbacks are posted to that webhook (see [payload](./CONFIGURATION.md#alert-webhook)).
