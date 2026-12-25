# ADR 0008: Preferences change the order, not the archive

- Status: accepted
- Date: 2026-12-25

## Context

Every reader got the same ranking, the same four sections and UK time, and one model endpoint decided whether a briefing arrived. Personal ranking can also hide what a reader should know, and a learned model of taste cannot explain itself.

## Decision

1. **Fixed, visible rules.** A follow adds 2 points, ratings move similar items by at most 1 point and fade over 30 days. A followed story says why it is there. Nothing is inferred from what is opened or asked.
2. **Limits on narrowing.** At least three important stories per issue are not followed ones. A mute does not hide events of 9 points or more; they keep one line.
3. **Preferences apply when briefings and alerts are made.** Stored scores, search, answers and the API stay the same for everyone who reads them.
4. **Topics and time zone are configuration, set once at startup.** `headlines` always exists, so that every item has a section and removed topics have somewhere to go.
5. **The backup endpoint takes over per call, after all attempts have failed.** Main and backup share one budget. Optional stages do not trigger a switch.

## Consequences

- Changing the time zone moves the date boundary of issues; on the day of the change one issue may be early or late.
- A backup model writes in a slightly different style. Entries record the model that produced them.
- `config.yaml` changes need a restart; preferences and sources changed in the chat do not.

## Alternatives

- **Learning from clicks or embeddings:** not explainable, and one reader gives too little data.
- **Sending each call to both endpoints:** twice the cost for a rare failure.
