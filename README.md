# Intel Hub

A self-hosted news and discussion collector that turns hundreds of daily items into two editorial briefings, a searchable archive and an internal API, while keeping LLM spending inside a fixed daily budget.

| Light mode (warm paper) | Dark mode |
| :---: | :---: |
| ![Evening digest in English, Light mode, rendered from synthetic data](docs/images/evening-brief-en-light.png) | ![Evening digest in English, Dark mode, rendered from synthetic data](docs/images/evening-brief-en-dark.png) |

<sub>Evening digest rendered from **synthetic data** in the English view (Light vs. Dark mode). Use the top-right toggle (`🌐 中 / EN`) to switch between Simplified Chinese and English offline. The pictures show the 0.4.2 layout; since 0.9.0 the file opens with one lead per story and expands on demand.</sub>

## What it does

- **Collects** RSS feeds, YouTube transcripts, Reddit and Hacker News threads, rising GitHub repositories, links you send to the bot, and text pushed over an internal API, all normalized to plain text.
- **Distils** them with any OpenAI-compatible LLM: scores each item, extracts summaries, stances and normalized entities (tickers, companies, macro bodies), and archives everything in SQLite with full-text search.
- **Briefs** you on Telegram: a quick morning overview at 07:15, an evening deep digest at 20:00 with web-verified context and community reaction, both as self-contained offline HTML files with a Chinese/English toggle, plus a Sunday weekly review that checks what the last one expected. Hours, time zone and sections are yours to set.
- **Follows your interests:** companies, people and sections you follow move up, muted ones disappear, and important news you did not ask for still gets through.
- **Answers** questions about the archive (just type them) with titles, dates and links, and serves the same archive to other services over an authenticated internal API.

## How it works

```mermaid
flowchart LR
  subgraph Collect["Collect hourly · 0 tokens"]
    S[RSS · YouTube transcripts · Reddit/HN · GitHub rising] --> N[Plain-text normalize<br/>SSRF-safe fetch]
    U[Telegram /add URL] --> N
    P[Edge pushers<br/>POST /api/v1/ingest] --> N
    N --> D{0-token dedup<br/>canonical URL + content hash}
  end
  D -->|new| R[(raw_items<br/>SQLite WAL + FTS5)]
  R --> W[LLM worker<br/>triage → extract]
  RL["Token-bucket limiter<br/>20% reserved for briefings and /ask"] -.-> W
  W --> I[(intel_entries<br/>model + prompt_version)]
  I --> B[Scheduler<br/>07:15 morning · 20:00 evening · Sunday weekly]
  WS[Optional web search<br/>+ HN comments] -.-> B
  B --> O[Offline HTML + Telegram]
  I --> Q["/ask Q&A"] --> O
  I --> API[Internal API :8100<br/>read token] --> C[Sibling services]
  W -. failures .-> A[Alert webhook]
```

Details: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

With the optional editor desk (`pipeline.editor_desk: on`, off by default), one model call groups the reports of the same event and rates them, and code scores, orders and picks the stories. See [ADR 0009](docs/adr/0009-editor-desk-and-ranking.md).

## Design highlights

1. **Collection costs nothing; the LLM runs on a budget.** Collectors never call the LLM. A token-bucket limiter with daily request and token budgets hard-reserves 20% for briefings and questions, so a busy news day cannot starve the evening digest. [ADR 0001](docs/adr/0001-zero-token-collection-and-budgeted-llm.md)
2. **Fetched content is hostile input.** An SSRF-hardened transport only connects to public IPs it has checked; every external text reaches the model inside nonce-tagged `<untrusted_content>` delimiters (the evening photo step passes image captions in plain tag delimiters instead), with no tools and strict JSON schema validation. [ADR 0002](docs/adr/0002-treat-fetched-content-as-hostile.md)
3. **Raw and extracted data are kept apart, with two timestamps.** Source text and LLM output live in separate tables; each output records its model and prompt version; publish time and ingest time are both stored; the evening digest uses a cursor, so retries neither skip nor repeat items, and the morning brief reads a rolling 16-hour window without claiming items, skipping those the evening digest already used. Each event appears once per issue, and a continuing story returns only as a follow-up with what is new. [ADR 0003](docs/adr/0003-raw-vs-extracted-and-bitemporal.md), [ADR 0006](docs/adr/0006-story-identity-and-repetition.md)
4. **No inbound public surface.** Telegram long polling only; the API stays on the container network with separate read and write tokens compared in constant time. [ADR 0004](docs/adr/0004-outbound-only-public-surface.md)
5. **Guardrails a machine can check.** The code is AI-written, so layer boundaries, size limits and silent-failure bans are enforced by an AST gate, offline tests and CI, not by convention. [ADR 0005](docs/adr/0005-machine-checkable-guardrails-for-ai-code.md)

## Prior art

Self-hosted LLM news digests are a crowded space. A few well-documented examples, as described in their own READMEs:

| Project | Sources | LLM | Output | License |
| :--- | :--- | :--- | :--- | :--- |
| [rcarmo/feed-summarizer](https://github.com/rcarmo/feed-summarizer) | RSS/Atom, optional Mastodon | Azure OpenAI | Static HTML pages and RSS feeds | MIT |
| [Pappet/ai_digest](https://github.com/Pappet/ai_digest) | RSS | Ollama or OpenRouter | HTML email | MIT |
| [ShoebillFeed](https://github.com/ShoebillFeed/ShoebillFeed) | RSS, Reddit, Mastodon, Telegram, arXiv and more | Ollama or Anthropic | Web app with feedback-based ranking | AGPL-3.0 |
| [siriusfreak/hackernews-summarizator](https://github.com/siriusfreak/hackernews-summarizator) | Hacker News, Lobsters, papers, GitHub Trending, blogs | Anthropic or any OpenAI-compatible endpoint | Telegram channel and website | MIT |

**Why another one.** Intel Hub's emphasis is different rather than broader:

- **Budget-reserving scheduler:** a hard reserve of the daily LLM quota for scheduled briefings and questions, not just a schedule.
- **Fetched content treated as hostile:** SSRF-safe transport plus prompt-injection isolation as first-class requirements.
- **An archive other services can query:** bi-temporal records, normalized entities and a token-protected internal API, not only a reading surface.
- **An editorial format:** offline single-file HTML briefings with deep stories, a short "briefs" column and photos.
- **Measured, not estimated:** in its first days the author's deployment collected about 540 items a day from 51 sources and used about 900 LLM requests and 2.4M tokens a day, with 8 of 9 scheduled briefings delivered on time ([figures](docs/BUILD_HISTORY.md#running-it)). LLM cost: a flat USD 10 a month (subscription to an OpenAI-compatible provider).

## Install in ten minutes

**Prerequisites**

- Docker Engine with the Docker Compose plugin, v2 or later (tested on v5.7.1). The bundled compose file uses the long bind-mount syntax with `create_host_path: false`; see the [Compose release notes](https://github.com/docker/compose/releases) and the note in [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) about [docker/compose#13602](https://github.com/docker/compose/issues/13602).
- Internet access at build time: the image downloads the OFL-licensed Noto Serif SC font for the HTML briefings.
- An OpenAI-compatible LLM endpoint (HTTPS, or a [local model](docs/CONFIGURATION.md#local-models)), a Telegram bot token from @BotFather, and your Telegram user id.

**Run** (from a clone of this repository)

```bash
cp .env.example .env                  # fill in LLM_*, TELEGRAM_*, and two different 32+ char API tokens
cp config.example.yaml config.yaml    # optional: edit sources
mkdir -p data && sudo chown 10001:10001 data   # container runs as UID/GID 10001
docker compose build
docker compose run --rm intel-hub python -m src.doctor   # checks everything and says what to fix
docker compose up -d
```

Send any question or `/help` to your bot. To let other containers call the API, or to bind it to one private IP, copy [`docker-compose.override.example.yml`](docker-compose.override.example.yml) to `docker-compose.override.yml`.

## Every day

- **Read** the short view of a briefing and press an item's button when you want its facts, viewpoints and sources.
- **Ask** by typing: `昨天美联储说了什么`, then `那对股价呢？`.
- **Shape it** with `/follow 英伟达`, `/mute 7天 加密货币`, or the `有用` / `没用` buttons.
- **Save or subscribe** by sending a link.

All of it: [`docs/USAGE.md`](docs/USAGE.md).

## When something breaks

1. Send `/status`. It says in plain words what is wrong and what to do.
2. If the bot does not answer, run `docker compose exec intel-hub python -m src.doctor`.
3. To try a change without sending anything, run `docker compose exec intel-hub python -m src.main --dry-run pm`.
4. The database is backed up every day: [restore a copy](docs/USAGE.md#backups).

## Optional features

Everything below can be left empty; Intel Hub degrades instead of failing.

| If you don't configure | What happens |
| :--- | :--- |
| `LLM_FALLBACK_*` (backup model endpoint) | While the only endpoint is down, briefings wait or fall back to stored summaries. |
| `TAVILY_API_KEYS` (web search) | `/ask` answers from the local archive only; evening stories use extracted content without web verification. |
| `OPS_NOTIFY_URL` (alert webhook) | No alerts are sent; failures are only logged. |
| `html_evening_images_enabled: false`, or a text-only `LLM_SYNTHESIS_MODEL` | Evening briefings have no photos. |
| `html_bilingual_enabled: false` | HTML briefings are Chinese only, with no language toggle and no translation calls. |
| `REDDIT_CLIENT_*`, `GITHUB_TOKEN` | Reddit and GitHub are read anonymously with lower rate limits. |

## Example output

One evening story, **synthetic** (invented for this README), in the original Chinese and in English:

> **E02 · 北地央行意外维持利率不变，市场此前押注降息**
> 事实：北地央行周四宣布维持基准利率 4.25% 不变，此前市场定价约七成概率降息 25 个基点。声明称服务业通胀"仍具黏性"。
> 立场：交易员认为央行在为下季度降息留余地；工会代表批评此举加重房贷负担。
> 社区：讨论区多数评论关注房贷利率走向，少数指出核心通胀数据确实未见回落。

> **E02 · Northland's central bank unexpectedly holds rates; markets had bet on a cut**
> Facts: The bank kept its base rate at 4.25% on Thursday; markets had priced about a 70% chance of a 25 bp cut. Its statement called services inflation "still sticky".
> Perspectives: Traders read it as keeping room for a cut next quarter; union representatives said it adds to mortgage pressure.
> Community: Most comments focus on where mortgage rates go next; a few note that core inflation really has not come down.

## Documentation

| Document | Contents |
| :--- | :--- |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Layers, data model, LLM budget, degradation, security model |
| [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) | Every `.env` and `config.yaml` setting, LLM endpoint requirements |
| [`docs/USAGE.md`](docs/USAGE.md) | Schedule and Telegram commands |
| [`docs/SOURCES.md`](docs/SOURCES.md) | Choosing sources |
| [`docs/INTERNAL_API_CONTRACT.md`](docs/INTERNAL_API_CONTRACT.md) | Internal HTTP API (`/api/v1`), with [`openapi.json`](docs/openapi.json) |
| [`docs/adr/`](docs/adr/README.md) | Architecture decision records, with an index |
| [`docs/BUILD_HISTORY.md`](docs/BUILD_HISTORY.md) | How the project was built |
| [`CHANGELOG.md`](CHANGELOG.md) · [`SECURITY.md`](SECURITY.md) · [`AGENTS.md` (v0.4.0)](https://github.com/fzh0919/intel-hub/blob/v0.4.0/AGENTS.md) | Changes, vulnerability reporting, rules for coding agents |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) · [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md) | How to contribute, community standards |

## How this was built

The code was written by AI coding agents under my direction; I did not write it myself. I acted as product owner and architect: I set the requirements, the architecture and its invariants, the prompts and scoring criteria, and a written plan for each version, and I reviewed and accepted the results against offline tests and the running system. [`docs/BUILD_HISTORY.md`](docs/BUILD_HISTORY.md) describes the workflow and the guardrails.

## Limitations and roadmap

**Limitations**

- Core synthesis, Telegram messages, Markdown archives and `/ask` are in Simplified Chinese; offline HTML briefings include an optional Chinese/English toggle.
- The weekly review page has no English view.
- The `headlines` section cannot be removed: it collects what fits nowhere else.
- Telegram is the only delivery channel.
- No evaluation set for LLM output quality.
- Single user, single process, single SQLite file.

**Roadmap**

- 1.0.0 follows after the 0.9 line has run for 14 days without a missed or repeated briefing.

## Development

```bash
uv venv --python 3.12.13
uv pip install --require-hashes -r requirements.lock
python -m compileall -q src tests
python -m unittest discover -s tests -p "test_*.py"
python scripts/audit_arch.py
```

The last three must pass before a change is done; CI runs them on every push to `main` and every pull request. Rules for coding agents, as published with 0.4.0, are in [`AGENTS.md`](https://github.com/fzh0919/intel-hub/blob/v0.4.0/AGENTS.md).

## License

[MIT](LICENSE)
