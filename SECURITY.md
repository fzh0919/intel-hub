# Security Policy

## Supported versions

| Version | Supported |
| :--- | :---: |
| `0.9.x` | Yes |
| `0.4.x` – `0.8.x` | No |
| `< 0.4` | No (never published) |

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub's **private vulnerability reporting**: open the repository's **Security** tab and choose **Report a vulnerability**. Do not open a public issue for security problems.

Include the affected version, a description of the issue, and steps to reproduce if you have them. This is a single-maintainer project, so there is no guaranteed response time.

## Security model at a glance

Intel Hub fetches untrusted web content and passes it to an LLM, so most of its defences are about that boundary. Details are in [`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md#security-model).

- **Fetched content is hostile input.** Collectors use an SSRF-hardened HTTP transport (public IPs only, ports 80/443, bounded body size and redirects), and all fetched text reaches the LLM wrapped in nonce-tagged `<untrusted_content>` delimiters (the evening photo step passes image captions in plain tag delimiters instead) with strict JSON schema validation of the output. See [ADR 0002](./docs/adr/0002-treat-fetched-content-as-hostile.md).
- **No inbound public surface.** Telegram is used through long polling only. The internal HTTP API on port `8100` is meant for a private Docker network or a single private LAN/VPN address, never `0.0.0.0` on a public host. See [ADR 0004](./docs/adr/0004-outbound-only-public-surface.md).
- **Split API tokens.** Write (`INTEL_INGEST_TOKEN`) and read (`INTEL_READ_TOKEN`) tokens must be different, at least 32 characters, and are compared in constant time.
- **LLM egress checks.** `LLM_BASE_URL` must use `https://`, must not contain credentials, and must use a hostname rather than a raw IP address. The same holds for `LLM_FALLBACK_BASE_URL`. With `LLM_ALLOW_PRIVATE_HTTP=true`, plain HTTP and raw IPs are accepted for private addresses only.
- **Secret redaction.** Known secrets, bearer tokens and Telegram bot URLs are masked in logs and alert payloads.
- **Non-root container.** The image runs as an unprivileged user (UID/GID `10001`), with all Linux capabilities dropped and `no-new-privileges` enabled in `docker-compose.yml`.

## Out of scope

- Running the internal API on a publicly reachable address.
- The security of the LLM endpoint, web search provider or alert webhook you configure.
