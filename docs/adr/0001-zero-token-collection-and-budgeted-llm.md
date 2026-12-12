# ADR 0001: Separate zero-token collection from budgeted LLM processing

- **Status:** accepted
- **Date:** 2026-12-06

## Context

The LLM endpoint has a per-minute rate limit and a daily request and token quota. Collecting sources is cheap; sending every item through an LLM is not. If background processing could use the whole quota, a busy news day would leave nothing for the briefings that are the point of the system, or for an on-demand question in the evening.

## Considered Options

Options recorded in the first blueprint and the hardening plan:

1. **When the daily quota resets.** Count the day from UK midnight (matches the schedule) or from UTC midnight (matches how providers reset quotas).
2. **Where to cluster stories.** A deterministic pre-clustering step (shared entities, title overlap) before synthesis, or let the synthesis model group stories itself from the top candidates per topic.
3. **When a call's budget lease is released.** Before or after its usage is written to the database.

## Decision

- Collectors run on a timer with **no LLM calls**: fetch, normalize to plain text, deduplicate, store as `PENDING`.
- A background worker drains the queue through one limiter: an RPM token bucket plus daily request and token budgets that **reset at UTC midnight** (option 1, matching the provider).
- **20% of the daily budget is hard-reserved** (`LLM_RESERVED_BUDGET_RATIO`) for briefings, the weekly review, photo selection and `/ask`. Background stages cannot touch it; reserved stages are served first when both wait for a token; `/ask` stops short of a floor kept for the scheduled digest.
- No separate clustering module: the synthesis model groups stories (option 2), which keeps the code smaller at some token cost.
- A lease is released **after** usage is logged (option 3). Releasing first would turn a brief over-count (fail-closed) into a race that could let background work breach the reserve (fail-open).
- Optional peak windows (`llm_peak_windows_utc`) slow the worker further for providers with peak pricing or tighter limits.

## Consequences

- Briefings run even after a heavy day; in the worst case background extraction pauses until UTC midnight.
- Latency from "published" to "extracted" depends on queue depth and budget, not on collection frequency.
- Every LLM stage must be registered as general or reserved; an unknown stage name raises instead of silently spending.
- Budget numbers are per deployment and must be set to match the user's own plan with their provider.

See [`src/engine/rate_limiter.py`](../../src/engine/rate_limiter.py) and [`ARCHITECTURE.md`](../ARCHITECTURE.md#llm-budget).
