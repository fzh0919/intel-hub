# ADR 0007: Events and evidence are decided by code

- Status: accepted
- Date: 2026-12-25
- Revised: section 1 by [ADR 0009](./0009-editor-desk-and-ranking.md), when `editor_desk` is on.

## Context

One event reported by five outlets was scored, extracted and offered to the briefing five times. Every deep story carried the heading "verified facts", including stories with one source and stories copied from a summary after a model failure. Nothing compared the numbers in a story with its sources.

## Decision

1. **Grouping uses rules only.** Reprints: SimHash to find candidates, shingle overlap of at least 0.7 to confirm. Reports: the strict matcher of [ADR 0006](./0006-story-identity-and-repetition.md) within 72 hours, blocked by contradicting numbers or directions. A missed match costs a duplicate, a wrong one hides news, so unclear pairs stay apart and any match can be undone. Grouping starts in `shadow`.
2. **Evidence labels are computed.** The label depends on the number of registrable domains behind a story, without reprints and discussion threads. A web result counts only if it confirms a number in the story.
3. **Numbers are looked up in the source text, not in the extracted summary**, which may already contain the mistake. Dates, ordinals, model names, years and plain counts of ten or less are not checked. A statement with an unsupported number is removed rather than corrected.

## Consequences

- A correct number that a source expresses unusually, or that the model computed, is lost with its sentence. The prompts therefore forbid computing and converting.
- Wrong names, quotations and causal claims are not caught.
- Two domains of one publisher count as two sources.

## Alternatives

- **Asking a model to verify:** the model that invents a number tends to confirm it, and it costs a call per story.
- **Embeddings for grouping:** postponed; the rules need no index and can be explained.
