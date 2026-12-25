# How This Was Built

## Who wrote what

The code in this repository was written by AI coding agents working under my direction. I did not write the code myself. My role was product owner and architect:

- the requirements and what the system is for;
- the architecture and the invariants it must never break (the "system laws" in [`AGENTS.md`](https://github.com/fzh0919/intel-hub/blob/v0.4.0/AGENTS.md), as published with 0.4.0);
- the prompts and scoring criteria that decide what counts as signal;
- a written construction plan for each version;
- review of the plans and the changes, and acceptance against the tests and the running system.

## Workflow

Each version followed the same loop:

1. **Spec.** A written plan: goal, files in scope, constraints, verification steps. Larger changes started from a repository-wide search, not from memory.
2. **Implementation.** An agent works through the plan on a separate branch.
3. **Review.** Plans and results were reviewed, in several cases by a second model as an adversarial reviewer, and corrected before merging.
4. **Gates.** Three offline checks must pass: `compileall`, the unit test suite, and the architecture gate. CI runs the same three on every push to `main` and every pull request, together with ruff, mypy, a check that the published API description matches the code, and a build and smoke test of the image.
5. **Deploy.** The container is rebuilt on a low-power mini PC and checked against the next scheduled briefing.

## Guardrails

Agent-written code drifts unless the rules are checked mechanically. The guardrails (a single rules file, an AST-based layer and size gate, offline-only tests, CI) are described in [ADR 0005](./adr/0005-machine-checkable-guardrails-for-ai-code.md).

## Timeline

Eleven private versions were built between 2026-12-06 and 2026-12-09; the 0.4.0 release work followed on 2026-12-10 and 2026-12-11; see the [changelog timeline](../CHANGELOG.md#before-040). Versions 0.4.1 to 0.5.1 were released between 2026-12-13 and 2026-12-21. The work listed as 0.6.0 to 0.9.0 was not released separately; it ships with 0.9.1.

## Where review changed the outcome

Three cases from the 0.4.0 release work, each found in review before it shipped:

1. **The migration would have run with no sources.** *Before:* the plan stopped tracking `config.yaml` in Git, so the next `git pull` on the server would delete it. With the short bind-mount syntax Docker then creates a *directory* in its place, and the old loader silently fell back to an empty configuration when the file was missing. *Found by:* an external review of the plan by a second model. *After:* startup fails with a clear message when the config file is missing or is a directory, the compose file asks Docker not to create the path, and the private config is copied onto the server after each pull.
2. **The leak gate could be bypassed by a stale clone.** *Before:* the pre-push check that keeps private details out of the public repository decided what the remote already had from the local remote-tracking branches. A clone whose `origin` still pointed at the old private address (which GitHub hands over once a same-named public repository exists) would scan only its newest commit and push the rest of the private history unscanned. *Found by:* the review pass, which reproduced the leak in a throw-away repository. *After:* for public targets the check asks the remote what it actually has (`git ls-remote`) and fails closed if it cannot; a regression test in the author's private infrastructure repository covers the case.
3. **The API contract disagreed with the code.** *Before:* the contract said an unknown `topic_hint` falls back to `headlines` and did not say what `/health` returns when the database check fails. *Found by:* reviewing each documented behaviour against the code while rewriting the docs. *After:* the contract states what the code does (HTTP 400 for an unknown `topic_hint`, 503 from `/health` on a failed database check) plus the real body-size limit and 429 thresholds.

## Running it

Measured on the author's deployment from its own database (read-only), first days of operation. Daily figures use the four full days 2026-12-07 to 2026-12-10.

| Measure | Value |
| :--- | :--- |
| Sources | 51 (RSS, Hacker News, GitHub rising) |
| Items collected per day | 495–570 (mean ≈ 540) |
| Items kept after triage | ≈ 58% overall; 310–336 extracted per day |
| LLM requests per day | 830–939 |
| LLM tokens per day (prompt + output) | 1.7M–2.9M (mean ≈ 2.4M) |
| LLM call success rate | 99.8% (3,585 of 3,591) |
| Scheduled briefings on time | 8 of 9 since the 2026-12-07 morning edition, each delivered within 6 minutes of 07:15 / 20:00; the other (2026-12-08 evening) was produced early, at 15:21, outside the schedule |
| Alerts | Not counted: alerts go to the external webhook and are not stored by Intel Hub |
| Monthly LLM cost | USD 10, flat: all of the usage above ran on one fixed-price subscription to an OpenAI-compatible provider |

## Evidence from here on

This repository starts from a snapshot at `0.4.0`; the private history was not migrated. From this release on, the public commit history is the record: commit messages state the intent of each change and the outcome of its review.
