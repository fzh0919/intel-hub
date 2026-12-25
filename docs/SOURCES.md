# Choosing Sources

Sources live in the `sources` list of your `config.yaml`. The full field reference is in [`CONFIGURATION.md`](./CONFIGURATION.md#sources); this page is about picking a good set. Restart the container after editing (`docker compose restart intel-hub`); `/sources` in Telegram shows each source's last success and circuit-breaker state.

## Start small

[`config.example.yaml`](../config.example.yaml) ships a neutral starter set of mainstream feeds, about three per topic:

| Topic | Starter sources |
| :--- | :--- |
| `headlines` | BBC World, NPR News, UN News |
| `politics` | BBC Politics, NPR Politics, The Guardian Politics |
| `finance` | Federal Reserve monetary press releases, ECB press releases, BBC Business |
| `tech_ai` | Hacker News front page, BBC Technology, GitHub rising repositories |

Replace them with your own. A few well-chosen sources per topic give better briefings than many overlapping ones: every item costs LLM budget for triage, and near-duplicates from many outlets crowd the candidate pool.

## Source types

| Type | Good for | Tips |
| :--- | :--- | :--- |
| `rss` | News sites, blogs, newsletters with a feed, official press releases | Set `fetch_full_text: true` when the feed only carries a teaser. Slow publishers (central banks, agencies) can use a longer `poll_interval_minutes`, e.g. `240`. |
| `hn` | Tech discussion | Uses the Hacker News Algolia API. `min_age_minutes`, `min_comments` and `min_score` wait until a thread has real discussion. |
| `reddit` | Community discussion on a subreddit | Set a descriptive `REDDIT_USER_AGENT`. Optional OAuth credentials raise the rate limit. |
| `youtube` | Talks, interviews, podcasts with transcripts | Needs the channel's `channel_id` (`UC…`). Only transcripts are ingested; `allow_metadata_fallback` lets long descriptions stand in when there is none. |
| `github_rising` | New repositories gaining stars quickly | Usually a trend signal rather than news: set `digest_eligible: false` so it feeds the weekly review and `/ask` but not daily briefings. A `GITHUB_TOKEN` raises the API limit. |

For sources Intel Hub cannot fetch itself (for example content that only exists inside an app), push plain text through [`POST /api/v1/ingest`](./INTERNAL_API_CONTRACT.md#21-post-apiv1ingest), or send a URL to the bot with `/add`.

## Checklist for a new source

1. **Topic.** Set `topic_hint` to one of your [topics](./CONFIGURATION.md#topics); the built-in ones are `headlines`, `politics`, `finance` and `tech_ai`.
2. **Feed works.** Open the feed URL and check it returns entries.
3. **Text quality.** If entries are one-line teasers, try `fetch_full_text: true` and check `/status` after the next sweep.
4. **Frequency.** Match `poll_interval_minutes` to how often the source publishes.
5. **Briefing or background.** Use `digest_eligible: false` for signal-only sources.
6. **Leaning (optional).** For political news, include outlets from both sides and label them with `lean`. Take the label from a published rating such as AllSides or Media Bias/Fact Check; it describes the outlet, not the single article. Accuracy comes first: a well-sourced outlet beats a balanced count. Use `outlet_note` to say who is behind an outlet, such as a state-run one; it is only shown, never used to select.
7. **Language (optional).** Sources need not be in English; briefings are written in Chinese either way. Numbers are checked in English, Chinese, German, French, Spanish, Italian, Russian, Japanese and Korean. In other languages, number words such as "million" are not recognized, and a true statement may be dropped.
8. **Unique id.** `source_id` must be unique; it is how health and items are tracked, so keep it stable once in use.

## Health and circuit breaker

Each failed fetch increases the source's consecutive-failure count; a success resets it. From the third consecutive failure the source is paused for 1, 2, 4 … hours (capped at 24), or for the server's `Retry-After` if it sent one. Past the alert threshold a message goes to the alert webhook if configured. Other sources keep running.
