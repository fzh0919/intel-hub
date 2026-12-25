"""Idempotent SQLite WAL + FTS5 schema and safe column migrations (L1)."""

from __future__ import annotations

import logging
import sqlite3

logger = logging.getLogger(__name__)

_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS raw_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_type TEXT NOT NULL,
        source_id TEXT NOT NULL,
        external_id TEXT,
        url TEXT,
        canonical_url_hash TEXT UNIQUE,
        content_hash TEXT,
        topic_hint TEXT NOT NULL DEFAULT 'general',
        title TEXT NOT NULL,
        author TEXT,
        published_at_ms INTEGER NOT NULL,
        published_at_estimated INTEGER NOT NULL DEFAULT 0,
        ingested_at_ms INTEGER NOT NULL,
        raw_text TEXT,
        char_count INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING',
        triage_score INTEGER,
        triage_topic TEXT,
        triage_reason TEXT,
        triaged_at_ms INTEGER,
        triage_prompt_version TEXT,
        retry_count INTEGER NOT NULL DEFAULT 0,
        error_msg TEXT
    );
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_raw_items_source_ext
    ON raw_items(source_id, external_id)
    WHERE external_id IS NOT NULL;
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_raw_items_content_hash
    ON raw_items(content_hash)
    WHERE content_hash IS NOT NULL;
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_raw_items_status_ingested
    ON raw_items(status, ingested_at_ms);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_raw_items_prune
    ON raw_items(ingested_at_ms)
    WHERE raw_text IS NOT NULL;
    """,
    """
    CREATE TABLE IF NOT EXISTS intel_entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        raw_item_id INTEGER NOT NULL REFERENCES raw_items(id) ON DELETE CASCADE,
        topic TEXT NOT NULL,
        importance_score INTEGER NOT NULL,
        stance TEXT NOT NULL,
        title_zh TEXT NOT NULL,
        summary_zh TEXT NOT NULL,
        key_claims_json TEXT NOT NULL DEFAULT '[]',
        catalysts_json TEXT NOT NULL DEFAULT '[]',
        quotes_json TEXT NOT NULL DEFAULT '[]',
        entities_text TEXT NOT NULL DEFAULT '',
        story_cluster_key TEXT,
        model_name TEXT NOT NULL,
        prompt_version TEXT NOT NULL,
        digest_id TEXT,
        published_at_ms INTEGER NOT NULL,
        extracted_at_ms INTEGER NOT NULL
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_intel_topic_pub
    ON intel_entries(topic, published_at_ms DESC);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_intel_digest_pub
    ON intel_entries(digest_id, importance_score DESC, published_at_ms DESC);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_intel_raw_item
    ON intel_entries(raw_item_id);
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS intel_fts USING fts5(
        title_zh,
        summary_zh,
        key_claims_json,
        entities_text,
        content='intel_entries',
        content_rowid='id',
        tokenize='trigram'
    );
    """,
    """
    CREATE TRIGGER IF NOT EXISTS intel_entries_ai
    AFTER INSERT ON intel_entries BEGIN
        INSERT INTO intel_fts(rowid, title_zh, summary_zh, key_claims_json, entities_text)
        VALUES (new.id, new.title_zh, new.summary_zh, new.key_claims_json, new.entities_text);
    END;
    """,
    """
    CREATE TRIGGER IF NOT EXISTS intel_entries_ad
    AFTER DELETE ON intel_entries BEGIN
        INSERT INTO intel_fts(intel_fts, rowid, title_zh, summary_zh, key_claims_json, entities_text)
        VALUES ('delete', old.id, old.title_zh, old.summary_zh, old.key_claims_json, old.entities_text);
    END;
    """,
    """
    CREATE TRIGGER IF NOT EXISTS intel_entries_au
    AFTER UPDATE OF title_zh, summary_zh, key_claims_json, entities_text ON intel_entries BEGIN
        INSERT INTO intel_fts(intel_fts, rowid, title_zh, summary_zh, key_claims_json, entities_text)
        VALUES ('delete', old.id, old.title_zh, old.summary_zh, old.key_claims_json, old.entities_text);
        INSERT INTO intel_fts(rowid, title_zh, summary_zh, key_claims_json, entities_text)
        VALUES (new.id, new.title_zh, new.summary_zh, new.key_claims_json, new.entities_text);
    END;
    """,
    """
    CREATE TABLE IF NOT EXISTS item_entities (
        intel_entry_id INTEGER NOT NULL REFERENCES intel_entries(id) ON DELETE CASCADE,
        entity_type TEXT NOT NULL,
        canonical_id TEXT NOT NULL,
        display_name TEXT NOT NULL,
        sentiment TEXT NOT NULL,
        confidence REAL NOT NULL,
        importance_score INTEGER NOT NULL,
        stance TEXT NOT NULL,
        published_at_ms INTEGER NOT NULL,
        PRIMARY KEY (intel_entry_id, entity_type, canonical_id)
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_item_entities_timeline
    ON item_entities(canonical_id, importance_score, published_at_ms DESC);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_item_entities_type_canon
    ON item_entities(entity_type, canonical_id, published_at_ms DESC);
    """,
    """
    CREATE TABLE IF NOT EXISTS digest_runs (
        uk_date TEXT PRIMARY KEY,
        window_start_ms INTEGER NOT NULL,
        window_end_ms INTEGER NOT NULL,
        item_count INTEGER NOT NULL,
        digest_markdown TEXT NOT NULL,
        archive_path TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'SYNTHESIZED',
        telegram_sent_at_ms INTEGER,
        telegram_chunks_json TEXT,
        sent_chunks INTEGER NOT NULL DEFAULT 0,
        html_archive_path TEXT,
        telegram_doc_sent INTEGER NOT NULL DEFAULT 0,
        created_at_ms INTEGER NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS weekly_reviews (
        week_key TEXT PRIMARY KEY,
        item_count INTEGER NOT NULL,
        review_markdown TEXT NOT NULL,
        archive_path TEXT NOT NULL,
        telegram_sent_at_ms INTEGER,
        telegram_chunks_json TEXT,
        review_json TEXT,
        html_archive_path TEXT,
        sent_chunks INTEGER NOT NULL DEFAULT 0,
        telegram_doc_sent INTEGER NOT NULL DEFAULT 0,
        created_at_ms INTEGER NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS digest_stories (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_key TEXT NOT NULL,
        uk_date TEXT NOT NULL,
        edition TEXT NOT NULL,
        story_code TEXT NOT NULL,
        topic TEXT NOT NULL,
        storyline_key TEXT NOT NULL DEFAULT '',
        headline TEXT NOT NULL,
        facts_text TEXT NOT NULL DEFAULT '',
        perspectives_text TEXT NOT NULL DEFAULT '',
        community_text TEXT NOT NULL DEFAULT '',
        fact_query TEXT,
        community_query TEXT,
        expert_query TEXT,
        enrichment_stats_json TEXT,
        entry_ids_json TEXT NOT NULL DEFAULT '[]',
        web_sources_json TEXT NOT NULL DEFAULT '[]',
        visual_blocks_json TEXT,
        tier TEXT NOT NULL DEFAULT 'deep',
        upgraded_from_morning INTEGER NOT NULL DEFAULT 0,
        follow_up_of TEXT NOT NULL DEFAULT '',
        major_turn INTEGER NOT NULL DEFAULT 0,
        created_at_ms INTEGER NOT NULL,
        UNIQUE(run_key, story_code)
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_digest_stories_date_code
    ON digest_stories(uk_date DESC, story_code);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_digest_stories_edition_created
    ON digest_stories(edition, created_at_ms DESC);
    """,
    """
    CREATE TABLE IF NOT EXISTS source_health (
        source_id TEXT PRIMARY KEY,
        source_type TEXT NOT NULL,
        last_attempt_at_ms INTEGER,
        last_success_at_ms INTEGER,
        consecutive_failures INTEGER NOT NULL DEFAULT 0,
        cooldown_until_ms INTEGER,
        last_error TEXT,
        items_ingested_total INTEGER NOT NULL DEFAULT 0
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS llm_usage_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        uk_date TEXT NOT NULL,
        stage TEXT NOT NULL,
        model_name TEXT NOT NULL,
        prompt_tokens INTEGER NOT NULL DEFAULT 0,
        cached_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        latency_ms INTEGER NOT NULL DEFAULT 0,
        success INTEGER NOT NULL DEFAULT 1,
        error_code TEXT,
        created_at_ms INTEGER NOT NULL
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_llm_usage_created
    ON llm_usage_logs(created_at_ms, stage, success);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_llm_usage_uk_date
    ON llm_usage_logs(uk_date, stage);
    """,
    """
    CREATE TABLE IF NOT EXISTS llm_usage_daily (
        uk_date TEXT NOT NULL,
        stage TEXT NOT NULL,
        model_name TEXT NOT NULL,
        calls INTEGER NOT NULL,
        failures INTEGER NOT NULL,
        prompt_tokens INTEGER NOT NULL,
        cached_tokens INTEGER NOT NULL,
        output_tokens INTEGER NOT NULL,
        PRIMARY KEY (uk_date, stage, model_name)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS app_state (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at_ms INTEGER NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS http_validators (
        source_id TEXT PRIMARY KEY,
        url TEXT NOT NULL,
        etag TEXT,
        last_modified TEXT,
        updated_at_ms INTEGER NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        topic TEXT NOT NULL,
        first_seen_ms INTEGER NOT NULL,
        last_seen_ms INTEGER NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS event_entries (
        intel_entry_id INTEGER PRIMARY KEY REFERENCES intel_entries(id) ON DELETE CASCADE,
        event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_event_entries_event ON event_entries(event_id);
    """,
    """
    CREATE TABLE IF NOT EXISTS text_fingerprints (
        raw_item_id INTEGER PRIMARY KEY REFERENCES raw_items(id) ON DELETE CASCADE,
        simhash INTEGER NOT NULL,
        created_at_ms INTEGER NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS preferences (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL CHECK (kind IN ('follow', 'mute')),
        target_type TEXT NOT NULL CHECK (target_type IN ('term', 'topic', 'source')),
        target TEXT NOT NULL,
        label TEXT NOT NULL,
        until_ms INTEGER,
        created_at_ms INTEGER NOT NULL,
        UNIQUE (target_type, target)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS story_votes (
        run_key TEXT NOT NULL,
        story_code TEXT NOT NULL,
        vote INTEGER NOT NULL CHECK (vote IN (-1, 1)),
        topic TEXT NOT NULL,
        entities_json TEXT NOT NULL,
        sources_json TEXT NOT NULL,
        created_at_ms INTEGER NOT NULL,
        PRIMARY KEY (run_key, story_code)
    );
    """,
)

_MIGRATION_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "raw_items": (
        ("published_at_estimated", "INTEGER NOT NULL DEFAULT 0"),
        ("triage_score", "INTEGER"),
        ("triage_topic", "TEXT"),
        ("triage_reason", "TEXT"),
        ("triaged_at_ms", "INTEGER"),
        ("triage_prompt_version", "TEXT"),
    ),
    "intel_entries": (
        ("entities_text", "TEXT NOT NULL DEFAULT ''"),
        ("story_cluster_key", "TEXT"),
        ("reprint_of", "INTEGER"),
    ),
    "digest_runs": (
        ("status", "TEXT NOT NULL DEFAULT 'SYNTHESIZED'"),
        ("telegram_chunks_json", "TEXT"),
        ("sent_chunks", "INTEGER NOT NULL DEFAULT 0"),
        ("html_archive_path", "TEXT"),
        ("telegram_doc_sent", "INTEGER NOT NULL DEFAULT 0"),
    ),
    "weekly_reviews": (
        ("telegram_chunks_json", "TEXT"),
        ("review_json", "TEXT"),
        ("html_archive_path", "TEXT"),
        ("sent_chunks", "INTEGER NOT NULL DEFAULT 0"),
        ("telegram_doc_sent", "INTEGER NOT NULL DEFAULT 0"),
    ),
    "digest_stories": (
        ("fact_query", "TEXT"),
        ("community_query", "TEXT"),
        ("expert_query", "TEXT"),
        ("enrichment_stats_json", "TEXT"),
        ("visual_blocks_json", "TEXT"),
        ("tier", "TEXT NOT NULL DEFAULT 'deep'"),
        ("follow_up_of", "TEXT NOT NULL DEFAULT ''"),
        ("major_turn", "INTEGER NOT NULL DEFAULT 0"),
    ),
}


def apply_schema(conn: sqlite3.Connection) -> None:
    """Create all tables, indexes, FTS5 virtual table, and sync triggers idempotently."""
    for stmt in _DDL_STATEMENTS:
        conn.execute(stmt)
    ensure_intel_unique_index(conn)


def ensure_intel_unique_index(conn: sqlite3.Connection) -> None:
    """Add uq_intel_raw_prompt only when legacy data has no duplicate extraction rows."""
    duplicate = conn.execute(
        "SELECT 1 FROM intel_entries GROUP BY raw_item_id, prompt_version HAVING COUNT(*) > 1 LIMIT 1"
    ).fetchone()
    if duplicate is not None:
        logger.warning(
            "Legacy duplicate (raw_item_id, prompt_version) rows found in intel_entries; "
            "skipping uq_intel_raw_prompt creation"
        )
        return
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_intel_raw_prompt ON intel_entries(raw_item_id, prompt_version)"
    )


def ensure_columns(conn: sqlite3.Connection) -> None:
    """Idempotently add any missing columns to existing tables without data loss."""
    for table, columns in _MIGRATION_COLUMNS.items():
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for col_name, col_def in columns:
            if col_name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")
