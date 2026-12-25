# ADR 0006: Story identity and repetition control for briefings

- **Status:** accepted
- **Date:** 2026-12-19
- **Changed since:** the reported memory now covers the last 14 days (at most 60 rows in the selection prompt) instead of yesterday only, and the HTML highlights are titled "30 秒速览".

## Context

Readers saw the same event repeatedly across briefings: once per topic in the same issue, again the next morning, and again in the next evening digest. The morning brief had the largest share: its 16-hour look-back overlapped the previous evening digest, it had no memory of what had already been reported, it wrote each topic in an isolated LLM call (so topics could not see each other), and an empty topic was treated as a failure whose fallback re-inserted old candidates. In the evening, the old stale check relied on an exact `storyline_key` plus an entry timestamp condition that almost never held, uncited siblings returned to a pool with no age limit, deduplication looked only at entry ids, and top-up upgraded brief items back to deep stories. The evening prompt also read morning stories from fields where the morning writer never stored them, so the evening digest never saw morning story bodies.

## Decision

### Strict same-event matching

[`src/common/story_match.py`](../../src/common/story_match.py) is a pure standard-library module used by the morning planner fallback, evening repeat filtering, in-issue deduplication and the read-only statistics script. No runtime pre-match is injected into prompts. Two stories are the same event when any of the following holds:

1. they share the same non-empty `storyline_key` (trimmed, lowercased); or
2. they share at least one non-generic entity and their normalized `headline_ratio` is at least `0.6`.

The rule is deliberately precision-first. A looser variant (two shared entities with `headline_ratio >= 0.35`) was rejected during review: different events about the same company or legislature routinely reach 0.35-0.55 similarity, and the deterministic path drops stories silently. Medium-overlap duplicates are left to the LLM planner and selection calls, which see every topic at once.

`headline_ratio` is `difflib.SequenceMatcher` similarity after lowercasing, removing a leading source attribution (such as `据 <outlet> 报道，`), whitespace and punctuation. An entity counts once even when both its `canonical_id` and `display_name` are present. A fixed list of generic entities (`us`, `united states`, `uk`, `china`, `eu`, `ai`, `government`, `congress`, `parliament`, and similar, also matched in canonical forms such as `UNITED_STATES`) never counts as shared evidence. The thresholds are module constants; if real issues show the wrong trade-off, a patch changes only those constants.

### Reported memory and follow-up fields

Digest stories gain two idempotent columns: `follow_up_of` (a reference `<run_key>:<story_code>`, empty for a new story) and `major_turn` (boolean; a major turning point that may be written in full). Reported memory for a run is built from the stories stored for given run keys: reference, topic, headline, the first 200 characters of `facts_text`, `storyline_key`, and up to six entities aggregated by frequency across the story's entries. The previous issue for a UK date is computed by UK calendar arithmetic (`date - 1 day`), not by subtracting 24 hours from a timestamp, so DST boundaries are safe. A `follow_up_of` value that does not match a memory reference is cleared to empty and logged as a new story.

### Morning brief: plan first, then write

The morning brief keeps its 16-hour window (no cursor cut, so late-ingested entries are not lost) and reads only unclaimed entries (`digest_id IS NULL`). A single `morning_plan` call across all topics uses the synthesis model, reserved budget and the memory of yesterday's evening and morning issues. It returns a list of stories with topic, entry ids, headline hint, storyline key, `follow_up_of` and `major_turn`. Code validates it: entry ids must be candidates, one entry belongs to at most one story, follow-up references must be memory refs, topics are legal, at most five stories per topic and at most `morning_max_total_stories` overall; stories are ordered by topic with ordinary follow-ups last and numbered `M1..Mn`. Only topics with assigned stories call the existing `morning_brief` writer, which receives the assigned stories and their full texts, must return the same codes, and carries follow-up fields from the plan. Ordinary follow-ups are a single sentence of at most 120 characters describing only the increment; a `major_turn` is written in full with the increment first. Writer failure degrades that topic deterministically from the plan (headline hint plus the entries' first summaries) and never resurrects old candidates. If every writer fails with a transient error (for example a provider outage), the run raises instead so the scheduler backs off and retries, as before this change. Empty topics are normal and render as `暂无隔夜新增`; an entirely quiet morning uses the existing empty-brief path.

If the planner itself fails, a deterministic fallback drops candidates that strictly match a memory story and whose entries were all published before the previous evening's digest timestamp, merges remaining cross-topic matches by topic priority (`politics` > `finance` > `tech_ai` > `headlines`), and proceeds with the old per-topic writer flow where an empty story list is allowed. The result is flagged `planner_fallback` and triggers the existing operations alert channel.

### Evening digest: no lower limit, age limit and repeat filtering

`evening_stories_per_topic_min` defaults to `0`; there is no padding to a per-topic minimum, while upper limits remain. A topic with nothing selected shows the existing "今日暂无高信号更新" state. The evening candidate pool is bounded by `evening_candidate_max_age_hours` (default 72 hours).

Repeat filtering compares selected stories only against yesterday's evening issue using strict matching: if every entry of a story was published before yesterday's evening digest timestamp, the story is stale, is dropped, and its entry ids are excluded from top-up. Otherwise the selection model decides. The selection prompt receives at most 30 memory rows of 200 characters plus entities and can mark `follow_up_of` and `major_turn`. After validation, an ordinary follow-up is forced to the `brief` tier and cannot be upgraded by top-up; a `major_turn` may remain deep and its dossier prompt receives up to 600 characters of the previous story's facts with the instruction to put the increment first. An ordinary follow-up's brief prompt asks for only the increment in at most 120 characters.

After plan normalization, an in-issue deduplication pass compares all story pairs (same topic and cross-topic) with the strict rule and keeps the better story by deep over brief, highest importance score, then topic priority; entry ids are merged (deduplicated, capped at ten). The morning-to-evening relationship remains intentionally allowed (morning stories may be upgraded when there are new developments).

### Rendering and observation

An ordinary follow-up renders as a single line: `↻ 跟进 [M7] <increment> · 前情 12-18 晚 E6`. A `major_turn` renders as a normal story with a `跟进 · 重大进展` tag and the previous story reference. Ordinary follow-ups sort to the end of their topic section, count toward limits, and are excluded from the HTML "今晨先读" highlights. Morning empty sections render as `暂无隔夜新增`. New interface strings are included in the embedded font subset. Labels are assembled deterministically, and increment text goes through bilingual translation like other story text.

No database counters are added. Each run emits one structured log line (`repetition run_key=... planned=... skipped=... follow_up=... major_turn=... stale_dropped=... in_run_merged=... planner_fallback=...`) and one line for every dropped or merged headline. [`scripts/repeat_stats.py`](../../scripts/repeat_stats.py) opens the database read-only (`mode=ro` and `PRAGMA query_only`) and reports in-issue repeat pairs, cross-issue stale/follow-up/new pairs by edition transition, and a per-issue trend table, with optional `--explain` signals and `--json` output.

## Considered options

- **Embeddings or vector retrieval:** deferred; not needed to control exact repeats and adds a dependency and embedding cost.
- **Pre-matching candidates in code before every prompt:** rejected; it would hard-code selection outside the model and hide context needed to tell a new development from a repeat.
- **Database counters for repeat metrics:** rejected; structured logs plus a read-only statistics script answer the one-week review without schema churn.
- **Reviewing weekly follow-up chains immediately:** out of scope until enough follow-up samples exist.
- **`absorbed_run_key` on entries:** rejected; yesterday-only repeat filtering and in-issue deduplication solve the observed cases without another state field.

## Consequences

- Morning briefs add one cross-topic `morning_plan` call per day on the reserved budget (roughly 6–13k input tokens); quiet days are allowed to be short.
- Evening selection now sees yesterday's evening stories with entities and can explicitly mark continuing stories.
- Repetition thresholds are centralized in one L0 module so tuning is a small patch.
- Operators should evaluate after one week with `scripts/repeat_stats.py --days 7` and by reviewing the structured log lines for dropped and merged headlines.
