-- Database layout as created by 0.5.1. Do not edit: the upgrade test starts from it.
CREATE TABLE raw_items (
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

CREATE TABLE intel_entries (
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

CREATE VIRTUAL TABLE intel_fts USING fts5(
        title_zh,
        summary_zh,
        key_claims_json,
        entities_text,
        content='intel_entries',
        content_rowid='id',
        tokenize='trigram'
    );

CREATE TABLE item_entities (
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

CREATE TABLE digest_runs (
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

CREATE TABLE weekly_reviews (
        week_key TEXT PRIMARY KEY,
        item_count INTEGER NOT NULL,
        review_markdown TEXT NOT NULL,
        archive_path TEXT NOT NULL,
        telegram_sent_at_ms INTEGER,
        telegram_chunks_json TEXT,
        created_at_ms INTEGER NOT NULL
    );

CREATE TABLE digest_stories (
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

CREATE TABLE source_health (
        source_id TEXT PRIMARY KEY,
        source_type TEXT NOT NULL,
        last_attempt_at_ms INTEGER,
        last_success_at_ms INTEGER,
        consecutive_failures INTEGER NOT NULL DEFAULT 0,
        cooldown_until_ms INTEGER,
        last_error TEXT,
        items_ingested_total INTEGER NOT NULL DEFAULT 0
    );

CREATE TABLE llm_usage_logs (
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

CREATE UNIQUE INDEX uq_raw_items_source_ext
    ON raw_items(source_id, external_id)
    WHERE external_id IS NOT NULL;

CREATE INDEX idx_raw_items_content_hash
    ON raw_items(content_hash)
    WHERE content_hash IS NOT NULL;

CREATE INDEX idx_raw_items_status_ingested
    ON raw_items(status, ingested_at_ms);

CREATE INDEX idx_raw_items_prune
    ON raw_items(ingested_at_ms)
    WHERE raw_text IS NOT NULL;

CREATE INDEX idx_intel_topic_pub
    ON intel_entries(topic, published_at_ms DESC);

CREATE INDEX idx_intel_digest_pub
    ON intel_entries(digest_id, importance_score DESC, published_at_ms DESC);

CREATE INDEX idx_intel_raw_item
    ON intel_entries(raw_item_id);

CREATE TRIGGER intel_entries_ai
    AFTER INSERT ON intel_entries BEGIN
        INSERT INTO intel_fts(rowid, title_zh, summary_zh, key_claims_json, entities_text)
        VALUES (new.id, new.title_zh, new.summary_zh, new.key_claims_json, new.entities_text);
    END;

CREATE TRIGGER intel_entries_ad
    AFTER DELETE ON intel_entries BEGIN
        INSERT INTO intel_fts(intel_fts, rowid, title_zh, summary_zh, key_claims_json, entities_text)
        VALUES ('delete', old.id, old.title_zh, old.summary_zh, old.key_claims_json, old.entities_text);
    END;

CREATE TRIGGER intel_entries_au
    AFTER UPDATE OF title_zh, summary_zh, key_claims_json, entities_text ON intel_entries BEGIN
        INSERT INTO intel_fts(intel_fts, rowid, title_zh, summary_zh, key_claims_json, entities_text)
        VALUES ('delete', old.id, old.title_zh, old.summary_zh, old.key_claims_json, old.entities_text);
        INSERT INTO intel_fts(rowid, title_zh, summary_zh, key_claims_json, entities_text)
        VALUES (new.id, new.title_zh, new.summary_zh, new.key_claims_json, new.entities_text);
    END;

CREATE INDEX idx_item_entities_timeline
    ON item_entities(canonical_id, importance_score, published_at_ms DESC);

CREATE INDEX idx_item_entities_type_canon
    ON item_entities(entity_type, canonical_id, published_at_ms DESC);

CREATE INDEX idx_digest_stories_date_code
    ON digest_stories(uk_date DESC, story_code);

CREATE INDEX idx_digest_stories_edition_created
    ON digest_stories(edition, created_at_ms DESC);

CREATE INDEX idx_llm_usage_created
    ON llm_usage_logs(created_at_ms, stage, success);

CREATE INDEX idx_llm_usage_uk_date
    ON llm_usage_logs(uk_date, stage);

CREATE UNIQUE INDEX uq_intel_raw_prompt ON intel_entries(raw_item_id, prompt_version);
