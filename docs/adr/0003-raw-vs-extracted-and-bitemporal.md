# ADR 0003: Separate raw and extracted data, keep two timestamps, use cursor briefings

- **Status:** accepted
- **Date:** 2026-12-06

## Context

The archive is meant to be queried later, by people and by other services, for questions like "what was said about this company over the last 30 days". That needs to know when something was published, not just when it arrived; it needs to tell which model and prompt produced a summary; and briefings must neither skip nor repeat items when a run is late, retried or triggered by hand.

## Considered Options

Options recorded in the first blueprint and the review before the first build:

1. **Briefing window.** A naive "last 24 hours" query, or a cursor: entries not yet assigned to a digest.
2. **Chinese and English full-text search in SQLite.** The default `unicode61` tokenizer (splits on spaces, so it fails on unspaced Chinese), the built-in `trigram` tokenizer, or a `jieba` pre-tokenized column.
3. **Number of tables.** The review cut proposed tables for ops events, runtime settings, scheduler runs and an alias table as unneeded; aliases stay in `config.yaml`.

## Decision

- `raw_items` holds the original plain text and its state machine; `intel_entries` holds LLM output tagged with `model_name` and `prompt_version`. Re-running extraction with a new prompt does not overwrite the source.
- Every item stores `published_at_ms` (source time; query filters use it, so results are point-in-time safe) and `ingested_at_ms` (arrival time), as UTC epoch milliseconds. `Europe/London` is used only for display and schedule boundaries.
- **Cursor briefings** (option 1): the evening digest selects entries whose `digest_id` is unassigned and claims the ones it uses; the morning brief reads without claiming. `digest_runs` has one row per run key (`YYYY-MM-DD-am` / `-pm`), so a run that already exists is not synthesized again.
- **FTS5 with the `trigram` tokenizer** (option 2), plus a `LIKE` fallback for terms shorter than three characters. No extra dependency.
- Schema changes are additive only (`CREATE TABLE IF NOT EXISTS`, add missing columns). Tables are never dropped.

## Consequences

- Late-arriving items are still picked up by the next evening digest, and a re-run digest is idempotent.
- Raw text can be pruned after a retention period while extracted entries, hashes and metadata remain.
- Trigram indexes are larger than word indexes; acceptable at single-user scale.
- Any future schema change must be written as an idempotent migration.
