# Architecture Decision Records

Why Intel Hub is built the way it is. Each record keeps the reasoning of its date; [`ARCHITECTURE.md`](../ARCHITECTURE.md) describes the current state.

| ADR | Decision |
| :--- | :--- |
| [0001](./0001-zero-token-collection-and-budgeted-llm.md) | Separate zero-token collection from budgeted LLM processing |
| [0002](./0002-treat-fetched-content-as-hostile.md) | Treat fetched content as hostile input |
| [0003](./0003-raw-vs-extracted-and-bitemporal.md) | Separate raw and extracted data, keep two timestamps, use cursor briefings |
| [0004](./0004-outbound-only-public-surface.md) | Outbound-only public surface |
| [0005](./0005-machine-checkable-guardrails-for-ai-code.md) | Machine-checkable guardrails for AI-generated code |
| [0006](./0006-story-identity-and-repetition.md) | Story identity and repetition control for briefings |
| [0007](./0007-events-and-evidence.md) | Events and evidence are decided by code |
| [0008](./0008-preferences-topics-and-backup-endpoint.md) | Preferences change the order, not the archive |
| [0009](./0009-editor-desk-and-ranking.md) | One editor desk call groups and rates; code ranks and picks |
