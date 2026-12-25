# ADR 0009: One editor desk call groups and rates, code ranks and picks

- Status: accepted (optional; off by default)
- Date: 2026-12-25

## Context

Each briefing chose its stories with a model call that gave every candidate a score from 1 to 10 on its own. The model could not compare candidates, so most of them landed on the same few values. Reports of one event in several languages or sections were often chosen twice. Per-section quotas made a quiet section fill up with weak stories while a busy one lost important ones. Old and new reports ranked the same, and so did fact and opinion.

## Decision

1. **One call merges and rates.** For the candidates of one briefing, the model (stage `editor_desk`) returns events. Each event names its reports, a short fact, a theme, four ratings from 0 to 3 (effect on the world, effect on the reader's region, interest, new development) and a basis: fact, claim, opinion or rumour. The region and interest ratings are used only when a region or interests are set. The model groups and rates. It does not order, pick or drop.
2. **Code scores and discounts.** The score is the weighted sum of the ratings, with a floor for clearly new, confirmed news, a bonus for each independent outlet beyond the first, and a bonus for a followed topic. The score is then discounted by the age of the newest report, by the basis, and by the number of events of the same theme already ranked higher. Major news is not discounted for theme repetition. Code orders the events and picks the stories with fixed score lines and limits.
3. **Repeat check.** A second short call compares the shortlisted events with earlier issues. A story is dropped only when the model names the earlier report that already covered it, and either no report is newer than that issue or the model finds no new fact.
4. **Fallback.** If the merge call fails, or leaves out more than a fifth of the candidates, the briefing uses the old selection path. If the model leaves out important reports, one more small call places them. Reports still missing then become events of their own, scored from their importance score, so they cannot be lost.
5. **Off by default.** `editor_desk: off` keeps the old behaviour. The weights, region and interests are settings in `config.yaml`, documented in [CONFIGURATION](../CONFIGURATION.md#editor-desk-optional).

## Consequences

- Ratings vary somewhat between runs. The same candidates can get a different rating or theme name on another day, so the top of the list changes a little from run to run.
- Quality depends on the model. A weaker model merges more wrongly. Code cannot see a wrong merge: two different stories can appear as one, and a missed merge shows a duplicate.
- The ratings are the model's judgement. Code does not check them against the facts. The discounts lower old, opinion and rumour items, but they do not check what the items say.
- Each briefing makes one more call with a larger prompt (up to 24,000 output tokens), plus the repeat check, and sometimes a repair call for reports the model left out. These calls use the reserved budget.
- The desk ignores several per-briefing limits. [CONFIGURATION](../CONFIGURATION.md#editor-desk-optional) lists them.
- Rules still add related reports from the event pool when a story is written ([ADR 0007](./0007-events-and-evidence.md)), so the archive keeps its rule-based groups.
- The checks so far are replays on a small archive, not a benchmark. The default weights are a starting point.

## Alternatives

- **Keep per-item scores and quotas:** predictable and cheap, but candidates cannot be compared, and quotas push weak stories into quiet sections.
- **Let the model order the whole list:** simpler, but the order cannot be explained or tuned, and it changes with small changes to the prompt.
- **Embeddings to group events:** still postponed, as in [ADR 0007](./0007-events-and-evidence.md). They need an index, and a rule would still have to decide what counts as the same event.
