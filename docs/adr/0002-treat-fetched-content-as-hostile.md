# ADR 0002: Treat fetched content as hostile input

- **Status:** accepted
- **Date:** 2026-12-06

## Context

Intel Hub fetches URLs it does not control (feed links, redirects, links pasted into Telegram, items pushed over the API) and passes their text to an LLM. Two things can go wrong. A URL or redirect can point at an internal address (SSRF), for example another service on the same network. And fetched text can contain instructions aimed at the model (prompt injection).

## Considered Options

No alternatives were written down at the time. The first blueprint listed this as one of seven foundational invariants, and the review before the first build only refined how it would be implemented. The implementation choices below record what was chosen; they are not a reconstructed comparison.

## Decision

**Network layer** ([`src/collectors/http_safe.py`](../../src/collectors/http_safe.py)):

- `http`/`https` only, ports 80 and 443 only, no credentials in URLs.
- Resolve the hostname, reject any address that is not globally routable (private, loopback, link-local, CGNAT `100.64.0.0/10`, multicast, unspecified), and connect to the address that was checked, so DNS cannot change the answer between check and connect.
- Follow redirects manually, at most 3 hops, re-validating each hop; drop `Authorization` and `Cookie` when a redirect changes origin.
- Accept only text MIME types and stop reading after 2 MiB.

**Model layer** ([`src/common/text_norm.py`](../../src/common/text_norm.py), [`src/pipeline/prompts.py`](../../src/pipeline/prompts.py), [`src/pipeline/llm_client.py`](../../src/pipeline/llm_client.py)):

- Every piece of external text (articles, comments, web search snippets) is wrapped in `<untrusted_content id="<nonce>">`, with a fresh nonce per call; any literal delimiter tags inside the content are neutralized first.
- The model has no tools. Its only output is JSON, validated against strict Pydantic schemas; an item whose output keeps failing validation is retried a limited number of times and then marked `FAILED`.
- Images used for evening photos are treated the same way: visible text in an image is data, not instructions.

## Consequences

- An injected instruction can at worst distort one item's summary or score; it cannot trigger actions or reach the network.
- Some legitimate pages are rejected (non-standard ports, non-text content, very large pages).
- The custom transport is more code to maintain than a default HTTP client, and it is covered by offline tests.
