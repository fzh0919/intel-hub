# Internal HTTP API Contract (`:8100`, `/api/v1`)

> **Scope**: Wire contract for sibling services on the same Docker network (read) and for edge pushers on a private LAN/VPN address (write), e.g. a phone or script that pushes plain text from sources Intel Hub cannot collect itself.
> **Network rule**: NEVER expose `:8100` to the public internet. Telegram long polling is the only public-facing channel. See [ADR 0004](./adr/0004-outbound-only-public-surface.md) and [`docker-compose.override.example.yml`](../docker-compose.override.example.yml).

> **Machine-readable**: [`openapi.json`](./openapi.json) lists every field, parameter and response. It is generated from the code; CI fails if it is out of date.

---

## 1. Base URLs & Authentication

| Caller | Base URL | Auth Header | Scope |
| :--- | :--- | :--- | :--- |
| Sibling services on a shared Docker network | `http://intel-hub:8100/api/v1` | `Authorization: Bearer <INTEL_READ_TOKEN>` | Read-only (`GET`) |
| Edge pushers on a private LAN/VPN address | `http://<private-ip>:8100/api/v1` | `Authorization: Bearer <INTEL_INGEST_TOKEN>` | Write-only (`POST /ingest*`) |
| Health probe (`src/healthcheck.py`, monitoring) | `http://127.0.0.1:8100/api/v1/health` | None (minimal non-sensitive payload) | Read-only status |

- Token comparison MUST use `hmac.compare_digest`.
- Missing/invalid token returns `401 Unauthorized`; wrong scope (e.g., read token calling `/ingest`) returns `403 Forbidden`.
- All request/response bodies use `application/json; charset=utf-8`.
- All timestamps are **UTC epoch milliseconds (`int`)**.

---

## 2. Write Endpoints (Edge / External Ingestion)

### 2.1 `POST /api/v1/ingest`

Submit a single pure-text item into `raw_items` (0-token canonical dedup + async queue).

**Request Body**:
```json
{
  "source_type": "manual_clip",
  "source_id": "phone_clipper",
  "external_id": "clip_20261206_001",
  "url": "https://example.com/article",
  "title": "Optional title (falls back to first line)",
  "author": "Channel or Author Name",
  "topic_hint": "finance",
  "published_at_ms": 1796550000000,
  "text": "Cleaned plain-text body content..."
}
```

| Field | Req | Rules |
| :--- | :---: | :--- |
| `source_type` | Yes | One of `android_wechat`, `android_x`, `manual_clip`, `rss`, `youtube`, `reddit`, `hn`, `github_rising`, `url` (the first three are meant for edge pushers) |
| `source_id` | Yes | Logical feed/channel identifier, 1–120 chars |
| `external_id` | Cond | Required if `url` is absent; used for deterministic idempotency when source has no stable URL |
| `url` | Cond | Required if `external_id` is absent; canonicalized before hashing |
| `title` | No | Max `300` chars; omitted -> first line of `text` (max 120 chars) |
| `author` | No | Max `120` chars |
| `topic_hint` | No | One of the configured topics (by default `headlines`, `politics`, `finance`, `tech_ai`); any other value is rejected with `400` |
| `published_at_ms` | No | UTC ms; omitted -> defaults to `ingested_at_ms` with `published_at_estimated=true` |
| `text` | Yes | Plain text, `50` to `200,000` chars (at least 50 non-whitespace); oversized text -> `413`. Request body max 2 MiB |

**Responses**:
- `202 Accepted` (new item queued):
  ```json
  {
    "status": "created",
    "raw_item_id": 421,
    "canonical_url_hash": "a1b2c3...",
    "content_hash": "d4e5f6..."
  }
  ```
- `200 OK` (idempotent hit on `canonical_url_hash`, `(source_id, external_id)`, or `content_hash`):
  ```json
  {
    "status": "duplicate",
    "raw_item_id": 398,
    "matched_by": "canonical_url_hash"
  }
  ```

### 2.2 `POST /api/v1/ingest/batch`

Accepts `{"items": [ ... ]}` (max `50` items, body max 12 MiB). Returns `{"results": [...]}` with a per-item `created` / `duplicate` / `error` result, so a pusher's retry loop can safely replay a batch without duplicating records. Status `202` if any item was created, else `200`.

Both ingest routes share a local safeguard of 120 requests per 60 seconds; beyond that they return `429`.

---

## 3. Read Endpoints (Sibling Services)

### 3.1 `GET /api/v1/intel`

Query distilled `intel_entries` with structured filters and optional FTS5 keyword search.

**Query Parameters**:
- `topic` (opt): Filter by a configured topic
- `entity` (opt): Filter by normalized `canonical_id` (case-insensitive, e.g., `NVDA`, `BARC.L`, `FED`)
- `entity_type` (opt): `TICKER | COMPANY | MACRO | TECH | TOPIC`
- `q` (opt): Keyword search via `intel_fts`
- `since_ms` / `until_ms` (opt): Filter strictly by **`published_at_ms`** (Point-in-Time safe)
- `min_score` (opt, default `1`): Minimum `importance_score` (`1–10`)
- `limit` (opt, default `20`, max `100`), `offset` (opt, default `0`)

**Response (`200 OK`)**:
```json
{
  "total": 42,
  "limit": 20,
  "offset": 0,
  "items": [
    {
      "id": 108,
      "topic": "finance",
      "importance_score": 8,
      "stance": "BULLISH",
      "title_zh": "英伟达 Blackwell 供应链良率更新",
      "summary_zh": "...",
      "key_claims": ["..."],
      "catalysts": ["..."],
      "entities": [
        {"entity_type": "TICKER", "canonical_id": "NVDA", "display_name": "NVIDIA", "sentiment": "BULLISH"}
      ],
      "source_type": "rss",
      "source_id": "rss_bbc_technology",
      "author": "BBC News",
      "url": "https://www.bbc.co.uk/news/...",
      "published_at_ms": 1796540000000,
      "published_at_estimated": false,
      "extracted_at_ms": 1796543600000,
      "prompt_version": "v3"
    }
  ]
}
```

### 3.2 `GET /api/v1/entities/{canonical_id}/timeline`

Returns the chronological sentiment and claim history of one normalized entity, e.g. for a research or reporting service that wants recent news context on a company or ticker.

**Query Parameters**:
- `days` (opt, default `30`, max `180`): Lookback window anchored on `published_at_ms`
- `min_score` (opt, default `6`)
- `limit` (opt, default `30`, max `100`)

**Response (`200 OK`)**:
```json
{
  "canonical_id": "NVDA",
  "entity_type": "TICKER",
  "display_name": "NVIDIA",
  "window_days": 30,
  "stance_breakdown": {"BULLISH": 9, "NEUTRAL": 4, "BEARISH": 2, "MIXED": 1},
  "entries": [
    {
      "intel_id": 108,
      "published_at_ms": 1796540000000,
      "published_at_estimated": false,
      "importance_score": 8,
      "stance": "BULLISH",
      "entity_sentiment": "BULLISH",
      "title_zh": "...",
      "summary_zh": "...",
      "key_claims": ["..."],
      "source_type": "rss",
      "author": "BBC News",
      "url": "https://..."
    }
  ]
}
```

### 3.3 `GET /api/v1/digests/latest`

Returns the most recent completed `digest_runs` record. `?uk_date=YYYY-MM-DD` resolves that day's latest edition (`-pm` then `-am`); exact run keys `YYYY-MM-DD-am` / `YYYY-MM-DD-pm` are also accepted.

```json
{
  "uk_date": "2026-12-07-pm",
  "issue_date": "2026-12-07",
  "edition": "pm",
  "status": "SENT",
  "window_start_ms": 1796590800000,
  "window_end_ms": 1796673600000,
  "item_count": 18,
  "digest_markdown": "# …",
  "created_at_ms": 1796673700000,
  "telegram_sent_at_ms": 1796673790000
}
```

`uk_date` is the run key and keeps its historical name; new clients should read `issue_date` and `edition`.

### 3.4 The archive, page by page

| Endpoint | Returns | Parameters |
| :--- | :--- | :--- |
| `GET /entries` | Entries in the order they were added, newest first. Use this to copy or follow the archive. | Filters of `/intel` except `offset`; `cursor` |
| `GET /digests` | Briefings, newest first | `edition` (`am`, `pm`), `since_date`, `cursor` |
| `GET /digests/{issue_key}` | One briefing with all stories, their evidence and sources, e.g. `2026-12-07-pm` | |
| `GET /stories` | Stories across briefings | `topic`, `storyline`, `since_date`, `cursor` |
| `GET /events`, `GET /events/{event_id}` | Reports grouped by event; one event with every report | `topic`, `since_ms`, `cursor` |
| `GET /weekly`, `GET /weekly/{week_key}` | Weekly reviews; one review, e.g. `2026-W50`. `review` is `null` for reviews older than 0.9.0. | `cursor` |
| `GET /sources/health` | Last success and failures in a row of every source | |
| `GET /usage` | Model calls and tokens per day, stage and model | `days` (default `30`, max `400`) |

Lists take `limit` (default `20`, max `100`) and return `{"items": [...], "next_cursor": ...}`. Pass `next_cursor` as `cursor` to get the next page; `null` means there is none. Items added while you page do not shift later pages.

### 3.5 `GET /api/v1/health`

Unauthenticated minimal liveness/readiness check for Docker `healthcheck` and internal monitoring. Returns `200` with `"status": "ok"`, or `503` with `"status": "degraded"` when the database check fails:
```json
{
  "status": "ok",
  "db_ok": true,
  "pending_raw_items": 14,
  "last_digest_date_uk": "2026-12-06",
  "uptime_sec": 84210
}
```

---

## 4. Standard Error Envelope

All `4xx`/`5xx` responses follow one consistent structure:
```json
{
  "error": {
    "code": "INVALID_PAYLOAD",
    "message": "Human-readable summary without leaking internal secrets"
  }
}
```

| HTTP Status | `error.code` | When |
| :---: | :--- | :--- |
| `400` | `INVALID_PAYLOAD` | Schema validation error, invalid parameter or missing `url` + `external_id` |
| `401` | `UNAUTHORIZED` | Missing or invalid Bearer token |
| `403` | `FORBIDDEN_SCOPE` | Read token used on write route (or vice versa) |
| `404` | `NOT_FOUND` | Unknown entity/digest date |
| `413` | `PAYLOAD_TOO_LARGE` | Body over the byte limit, text over `200,000` chars, or batch over `50` items |
| `429` | `RATE_LIMITED` | More than 120 ingest requests in 60 seconds |
| `500` | `INTERNAL_ERROR` | Unexpected failure (logged, and sent to the alert webhook if configured) |
