# ADR 0005: Machine-checkable guardrails for AI-generated code

- **Status:** accepted
- **Date:** 2026-12-06 (CI added 2026-12-11)

## Context

The code in this repository is written by AI coding agents under the author's direction (see [`BUILD_HISTORY.md`](../BUILD_HISTORY.md)). Agents work fast and tend to drift: importing across layers, letting files grow, swallowing exceptions, or "fixing" a test by weakening it. Rules that live only in a prompt are forgotten between sessions. The rules that matter have to be checked by a machine on every change.

## Considered Options

Options recorded in the release design log:

1. **Where the gates run:** only locally before each change, or also in CI on every push and pull request. CI makes the guardrails publicly verifiable and catches Linux-only problems.
2. **Python version in CI:** hard-code a patch version in the workflow, or read it from `.python-version`, the same file local tools use.
3. **How a change list is built:** from file and line references written in planning documents, or from a full search of the repository run before work starts. Two reviews found references the documents had missed, so the search result is the change list.

## Decision

- **[`AGENTS.md`](https://github.com/fzh0919/intel-hub/blob/v0.4.0/AGENTS.md)** is the single rules file agents read first (published with 0.4.0; later revisions are kept with the author's private notes): system laws, layer map, commands, security rules.
- **[`scripts/audit_arch.py`](../../scripts/audit_arch.py)** (standard library, AST-based) fails on cross-layer imports, import cycles, files over 600 lines and silently swallowed exceptions, and warns on files over 450 lines and functions over 60.
- **Offline unit tests** only: no network access, so they are deterministic and fast.
- The three gates (`compileall`, `unittest`, `audit_arch.py`) must pass before a change is called done, and **CI runs them on every push and pull request** (option 1), with the Python version read from `.python-version` (option 2).
- Work is planned in writing before code changes, and large changes start from a repository-wide search (option 3).

## Consequences

- Layer violations and silent failures are caught mechanically, not by reviewer attention.
- The gates check structure, not judgement: product quality, prompt quality and design still need human review.
- Size caps occasionally force a file split that a human might not have chosen.
