# Usage

Intel Hub runs unattended. You interact with it through a private Telegram chat with your bot; other services can read from it over the [internal API](./INTERNAL_API_CONTRACT.md).

**Output language:** core synthesis, Telegram messages, Markdown archives and `/ask` are in Simplified Chinese; offline morning and evening HTML briefings include a built-in Chinese/English toggle in the top-right masthead (`pipeline.html_bilingual_enabled`, default `true`).

## Schedule

Times are local time in `time_zone` (default `Europe/London`). The zone and each time can be changed in [`config.yaml`](./CONFIGURATION.md#pipeline).

| Job | When | LLM budget | What it does |
| :--- | :--- | :--- | :--- |
| Collection | Every sweep (default hourly per source) | None | Fetches due sources in parallel (at most two minutes each), normalizes to plain text, deduplicates, stores in `raw_items`. |
| Background worker | Continuously | General pool | Triage scoring in batches of eight, then structured extraction of items above `triage_min_score`. Slows down inside configured peak windows. |
| Morning brief | Daily 07:15 | Reserved pool | Reports only new overnight developments across your topics: one `morning_plan` call plans all topics against the last 14 days of issues, then each topic with stories is written as `M1…Mn`. Follow-ups are one line; a `major_turn` is written in full. Quiet topics show `暂无隔夜新增`, and quiet days may be short. Does not claim entries. |
| Evening digest | Daily 20:00 | Reserved pool | Picks the day's stories per topic without padding quiet topics. Deep stories (`E1…En`) get facts, perspectives and community reaction, backed by up to three web searches each; remaining stories go into a short "briefs" column. Repeats of earlier issues with no newer facts are dropped, ordinary follow-ups stay one-line briefs, and same-event stories within the issue are merged. |
| Weekly review | Sunday 21:30 | Reserved pool | What changed this week and what it means, the main storylines, a check of last week's outlook, and what to watch next, each with sources. A verdict without a source stays open. |
| Breaking alerts | Checked every 30 seconds, except between 22:30 and 07:30 | None | Off until you turn them on in `/settings`. Sends an event of 9 points or more that two independent publishers report and that you follow or that is a headline. At most three a day. |
| Maintenance | Daily 02:15 | None | Backs up the database, then clears raw text older than `RAW_TEXT_RETENTION_DAYS` (metadata and dedup hashes are kept; text behind an evening digest stays for at least 90 days). |

If the service was down at the scheduled time, last evening's digest is still produced before the next morning brief is due, and the weekly review within 48 hours.

If a briefing is interrupted, the next attempt within three hours keeps the stories that were already written. If the model could not select the stories the first time, it starts over.

### Editor desk (optional)

With `editor_desk: on` in [`config.yaml`](./CONFIGURATION.md#editor-desk-optional), the morning brief and the evening digest choose their stories this way. One model call groups the reports of one event, also across languages and sections, and rates each event. A second, short call compares the chosen events with earlier issues. Code then scores, orders and picks the stories. The model does not decide the order.

What changes for you:

- Sections, layout and delivery stay the same. Inside a section, stories follow their score; in the morning brief, ordinary follow-ups still come last.
- Older reports count for less, and so do claims, opinions and rumours. The third and later stories of one theme count for less, unless the news is major.
- A story that an earlier issue already reported is left out unless something new happened since.
- In the evening digest, every report of a printed story is marked as used, so it is not offered again.
- A story chosen by the desk shows a rating line in `/story`, for example `评分 47：世界 2 · 本地 1 · 兴趣 2 · 新进展 2 · 折扣 ×0.8`. The score ranks the story: the higher, the earlier. Followed stories and stories with several outlets get extra points before the discount. The four ratings run from 0 to 3. `本地` is 0 when no region is set, and `兴趣` is 0 when no interests are set. `折扣 ×0.8` appears when the score was discounted, and `重大` marks major news. Stories written without the desk have no rating line.

A rating is the model's judgement, not a check of the facts. Ratings vary somewhat from run to run, so the same story may get a different score on another day, and the quality depends on the model you use.

### What the labels mean

| Label | Meaning |
| :--- | :--- |
| `多源印证（N 家）` | N independent publishers. Reprints of one text count once; Hacker News and Reddit do not count. A web page counts only if it states a number the story uses. |
| `单一来源` | One publisher. |
| `仅社区讨论` | Only discussion threads. |
| `未复核` | The model was unavailable; you see the stored summary. |

If at least two of a story's outlets have a [`lean`](./CONFIGURATION.md#sources) label, the counts follow: `多源印证（4 家） · 左 2 · 中 1 · 右 1`. They show who reported the event, not what the public thinks. When left and right outlets describe it differently, the text says so in one sentence. An outlet's [`outlet_note`](./CONFIGURATION.md#sources) is shown there too, e.g. `单一来源 · 官方媒体` or `多源印证（3 家） · 含官方媒体`.

The label counts sources; it does not prove that they are right. Numbers are compared with the text of the sources by code, and statements with a number from nowhere are removed. Names, quotations and conclusions are not checked this way.

Briefings are sent as one self-contained `.html` file (fonts embedded, works offline) plus a short Telegram summary. The file opens with one lead per story; `全部展开` opens every story, and printing always includes the full text. `在 Telegram 追问` opens the item in the bot. With `html_briefing_enabled: false` they are sent as full-text messages instead. Evening deep stories can include photos chosen by the synthesis model (`html_evening_images_enabled`); the morning brief is always text-only. Markdown copies are archived under `INTEL_ARCHIVE_DIR`.

## Telegram commands

The bot only answers your own private chat (`TELEGRAM_CHAT_ID`). Most things need no command:

- **Ask:** type a question. A follow-up keeps the subject for 30 minutes; reply to a message to ask about that message. Periods such as `昨天`, `上周五` or `12 月 1 日到 7 日` limit the answer to that time.
- **Read:** press an item's button below a briefing to see its facts, viewpoints and sources.
- **Ask about one item:** `E6 影响谁` means the latest issue, `12-18 晚 E6 影响谁` that issue.
- **Save a page:** send its link. `订阅这个网站` below the reply follows the whole site.
- **Shape the briefings:** press `有用` or `没用` below an item, or `关注` / `少看` for what it is about.

| Command | LLM cost | Description |
| :--- | :--- | :--- |
| `/today [topic]` | None | Items of the latest day with a briefing. `topic` is the key or name of a section, such as `finance`. |
| `/follow [name]` | None | Follow a company, person, keyword or section; without a name, list what you follow. |
| `/mute [7天\|30天\|永久] <name>` | None | Leave something out for a while. Also takes a section or a source id. |
| `/settings` | None | Everything you follow and mute, your ratings, and the switch for breaking alerts. |
| `/find <words>` | None | Search the archive. Topic and period can be part of the words: `/find 上周 关税 finance`. |
| `/line <item>` | None | How a story developed over earlier issues, e.g. `/line 12-18 E6`. Also a button below the item. |
| `/entry <id>` | None | One archive entry with the other reports of the same event. `/split <id>` separates a wrong match. |
| `/weekly` | None | Latest weekly review with its HTML file. |
| `/ask <question>` | Reserved pool | Same as typing the question. Uses web search according to `qa_web_mode`; `/ask !…` always does. |
| `/ask #<id> [question]` | Reserved pool | Ask about one stored entry. |
| `/new` | None | Start a new subject. |
| `/cancel` | None | Stop running questions and page fetches. |
| `/add <url> [topic]` | Queued | Same as sending the link, with a topic. Reports a dedup hit if the item is already stored. |
| `/digest [am\|pm\|topic]` | None | Send a saved briefing again, or one topic of it. `/digest text [am\|pm]` sends plain text. |
| `/digest run [am\|pm]` | Reserved pool | Get a briefing now (default `pm`). Before the scheduled time this is a preview that does not affect the scheduled issue; afterwards it is the official issue if that is still missing. |
| `/entity <name> [days]` | None | Sentiment timeline of an entity, e.g. `/entity NVDA 30` (default 30 days, max 180). |
| `/sources` | None | Failing sources first; buttons show, test, stop and start each one. `/sources add <url>` follows a site, feed, YouTube channel or subreddit after showing samples. |
| `/quota` | None | Today's (UTC) request and token use, and the state of the reserved budget. |
| `/status` | None | Whether everything works, what does not and what to do about it. Buttons show the details. |

### How preferences work

- Following adds 2 points to an item's rank and shows `因为你关注…`. Ratings move similar items by at most one point and fade out within 30 days.
- Every issue keeps at least three important stories that you do not follow.
- Muted items stay out of briefings and alerts. An event of 9 points or more still gets one line. The archive, `/find` and answers are not affected.
- Scores are stored unchanged; only the order of a briefing depends on your preferences.

## Preview without sending

```bash
docker compose exec intel-hub python -m src.main --dry-run pm   # or am, weekly
```

This collects nothing and sends nothing. It writes the briefing from what is stored, saves it under `archives/preview/` and prints it. Its model calls count towards today's budget.

## Health and monitoring

`python -m src.doctor` checks both configuration files, the model endpoints, the bot, storage, web search and every source, and prints a fix next to each problem. It exits with 1 if something must be fixed. `--no-sources` skips fetching the sources.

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

To see how much of the collected material reached one briefing, run the read-only funnel report:

```bash
docker compose exec intel-hub python scripts/digest_stats.py --date 2026-12-24-pm
```

To check archive search after a change, run the evaluation script. It needs no network and no model:

```bash
python scripts/eval_retrieval.py
```

With `--cases my.json --db copy.db` it runs your own questions against a copy of your database.
