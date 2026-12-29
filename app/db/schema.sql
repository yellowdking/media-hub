PRAGMA journal_mode = WAL;
PRAGMA busy_timeout = 5000;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rss_feeds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,
    site_origin TEXT NOT NULL DEFAULT '',
    icon_path TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    interval_seconds INTEGER NOT NULL DEFAULT 600 CHECK(interval_seconds >= 300),
    use_proxy INTEGER NOT NULL DEFAULT 0,
    for_chase INTEGER NOT NULL DEFAULT 1,
    for_backfill INTEGER NOT NULL DEFAULT 1,
    site_cookie TEXT NOT NULL DEFAULT '',
    last_fetched_at TEXT,
    last_status TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    last_item_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rss_items (
    guid_key TEXT PRIMARY KEY,
    feed_id INTEGER NOT NULL,
    feed_name TEXT NOT NULL DEFAULT '',
    raw_title TEXT NOT NULL,
    rss_category TEXT NOT NULL DEFAULT '',
    pub_date TEXT NOT NULL DEFAULT '',
    download_url TEXT NOT NULL DEFAULT '',
    enclosure_bytes INTEGER NOT NULL DEFAULT 0,
    seeders INTEGER NOT NULL DEFAULT -1,
    parsed_json TEXT NOT NULL DEFAULT '{}',
    tmdb_id INTEGER,
    tmdb_kind TEXT NOT NULL DEFAULT '',
    fetched_at TEXT NOT NULL,
    FOREIGN KEY(feed_id) REFERENCES rss_feeds(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS tmdb_catalog (
    tmdb_id INTEGER NOT NULL,
    tmdb_kind TEXT NOT NULL DEFAULT 'tv',
    category TEXT NOT NULL DEFAULT 'tv',
    title TEXT NOT NULL DEFAULT '',
    original_title TEXT NOT NULL DEFAULT '',
    aliases_json TEXT NOT NULL DEFAULT '[]',
    year INTEGER,
    poster_path TEXT NOT NULL DEFAULT '',
    overview TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    is_ended INTEGER NOT NULL DEFAULT 0,
    genres_json TEXT NOT NULL DEFAULT '[]',
    number_of_seasons INTEGER NOT NULL DEFAULT 0,
    seasons_json TEXT NOT NULL DEFAULT '{}',
    aired_episodes_json TEXT NOT NULL DEFAULT '[]',
    fetched_at TEXT NOT NULL,
    PRIMARY KEY(tmdb_id, tmdb_kind)
);

CREATE TABLE IF NOT EXISTS tmdb_mappings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    norm_key TEXT NOT NULL UNIQUE,
    title_cn TEXT NOT NULL DEFAULT '',
    title_en TEXT NOT NULL DEFAULT '',
    tmdb_id INTEGER NOT NULL,
    tmdb_kind TEXT NOT NULL DEFAULT 'tv',
    category TEXT NOT NULL DEFAULT 'tv',
    tmdb_name TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'manual',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tmdb_id INTEGER NOT NULL,
    tmdb_kind TEXT NOT NULL DEFAULT 'tv',
    category TEXT NOT NULL DEFAULT 'tv',
    title TEXT NOT NULL DEFAULT '',
    poster_path TEXT NOT NULL DEFAULT '',
    target_spec_key TEXT NOT NULL DEFAULT '',
    target_resolution TEXT NOT NULL DEFAULT '',
    target_dr TEXT NOT NULL DEFAULT '',
    target_hfr INTEGER NOT NULL DEFAULT 0,
    target_platform TEXT NOT NULL DEFAULT '',
    sdr_fallback INTEGER NOT NULL DEFAULT 1,
    allow_dv INTEGER NOT NULL DEFAULT 0,
    exclude_tags_json TEXT DEFAULT NULL,
    only_new INTEGER NOT NULL DEFAULT 0,
    anchor_season INTEGER NOT NULL DEFAULT 0,
    anchor_episode INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'paused', 'completed', 'ignored')),
    source TEXT NOT NULL DEFAULT 'manual',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(tmdb_id, tmdb_kind)
);

CREATE TABLE IF NOT EXISTS pending_identifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    norm_key TEXT NOT NULL,
    torrent_hash TEXT NOT NULL DEFAULT '',
    qb_client TEXT NOT NULL DEFAULT '',
    download_id INTEGER,
    raw_title TEXT NOT NULL,
    title_guess TEXT NOT NULL DEFAULT '',
    title_en TEXT NOT NULL DEFAULT '',
    year INTEGER,
    category TEXT NOT NULL DEFAULT 'tv',
    candidates_json TEXT NOT NULL DEFAULT '[]',
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'resolved', 'dismissed')),
    resolved_tmdb_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS low_rating_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tmdb_id INTEGER NOT NULL,
    tmdb_kind TEXT NOT NULL DEFAULT 'tv',
    title TEXT NOT NULL,
    douban_id TEXT NOT NULL DEFAULT '',
    douban_rating REAL NOT NULL DEFAULT 0.0,
    douban_rating_count INTEGER NOT NULL DEFAULT 0,
    min_rating REAL NOT NULL DEFAULT 6.5,
    emby_path TEXT NOT NULL DEFAULT '',
    cloud_path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'dropped', 'kept')),
    last_error TEXT NOT NULL DEFAULT '',
    qb_cleanup_status TEXT NOT NULL DEFAULT 'pending',
    cloud_cleanup_status TEXT NOT NULL DEFAULT 'pending',
    drop_requested INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(tmdb_id, tmdb_kind)
);

CREATE TABLE IF NOT EXISTS download_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tmdb_id INTEGER,
    tmdb_kind TEXT NOT NULL DEFAULT 'tv',
    title TEXT NOT NULL DEFAULT '',
    season INTEGER NOT NULL DEFAULT 1,
    episodes_json TEXT NOT NULL DEFAULT '[]',
    spec_key TEXT NOT NULL DEFAULT '',
    match_level INTEGER NOT NULL DEFAULT 2,
    torrent_hash TEXT NOT NULL DEFAULT '',
    qb_client TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    save_path TEXT NOT NULL DEFAULT '',
    raw_title TEXT NOT NULL,
    site_name TEXT NOT NULL DEFAULT '',
    download_url TEXT NOT NULL DEFAULT '',
    resolution TEXT NOT NULL DEFAULT '',
    is_hdr INTEGER NOT NULL DEFAULT 0,
    is_hfr INTEGER NOT NULL DEFAULT 0,
    platform TEXT NOT NULL DEFAULT '',
    per_episode_gb REAL NOT NULL DEFAULT 0.0,
    quality_tier INTEGER NOT NULL DEFAULT 0,
    quality_score INTEGER NOT NULL DEFAULT 0,
    is_upgrade INTEGER NOT NULL DEFAULT 0,
    supersedes_id INTEGER,
    status TEXT NOT NULL DEFAULT 'dry_run'
        CHECK(status IN ('dry_run', 'pushed', 'completed', 'superseded', 'cleaned', 'failed')),
    cleanup_status TEXT NOT NULL DEFAULT 'none'
        CHECK(cleanup_status IN ('none', 'waiting_new_complete', 'cleaned')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS qb_clients (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    host TEXT NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    password TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    last_status TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    last_checked_at TEXT
);

CREATE TABLE IF NOT EXISTS qb_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_name TEXT NOT NULL,
    category TEXT NOT NULL,
    delay_start_hours REAL NOT NULL DEFAULT 0,
    seed_mode TEXT NOT NULL DEFAULT 'none' CHECK(seed_mode IN ('none', 'fixed', 'random')),
    seed_fixed_minutes INTEGER NOT NULL DEFAULT 0,
    seed_random_min INTEGER NOT NULL DEFAULT 1,
    seed_random_max INTEGER NOT NULL DEFAULT 30,
    move_after_hours REAL NOT NULL DEFAULT 0,
    move_target_dir TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    UNIQUE(client_name, category)
);

CREATE TABLE IF NOT EXISTS qb_delete_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    client_name TEXT NOT NULL DEFAULT '',
    categories TEXT NOT NULL DEFAULT '',
    duration_seconds INTEGER NOT NULL DEFAULT 0,
    delete_files INTEGER NOT NULL DEFAULT 1,
    max_delete_count INTEGER NOT NULL DEFAULT 0,
    sort_by TEXT NOT NULL DEFAULT 'added_asc',
    conditions_json TEXT NOT NULL DEFAULT '[]',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS qb_seeding_state (
    state_key TEXT PRIMARY KEY,
    client_name TEXT NOT NULL,
    torrent_hash TEXT NOT NULL,
    elapsed_minutes REAL NOT NULL DEFAULT 0.0,
    target_minutes INTEGER,
    last_active_ts REAL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rename_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1,
    scan_dir TEXT NOT NULL DEFAULT '',
    match_pattern TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'offset' CHECK(mode IN ('offset', 'replace')),
    source_season INTEGER NOT NULL DEFAULT 1,
    target_season INTEGER NOT NULL DEFAULT 1,
    episode_offset INTEGER NOT NULL DEFAULT 0,
    episode_pad_width INTEGER NOT NULL DEFAULT 0,
    source_year TEXT NOT NULL DEFAULT '',
    target_year TEXT NOT NULL DEFAULT '',
    replace_find TEXT NOT NULL DEFAULT '',
    replace_with TEXT NOT NULL DEFAULT '',
    use_regex INTEGER NOT NULL DEFAULT 0,
    apply_scope TEXT NOT NULL DEFAULT 'both' CHECK(apply_scope IN ('file', 'dir', 'both')),
    rename_folder INTEGER NOT NULL DEFAULT 1,
    use_qb_api_first INTEGER NOT NULL DEFAULT 1,
    tmdb_id INTEGER,
    max_source_ep INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rename_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_id INTEGER,
    old_path TEXT NOT NULL,
    new_path TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('dry_run', 'renamed', 'failed')),
    error_msg TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY(rule_id) REFERENCES rename_rules(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS rename_applied (
    rule_id INTEGER NOT NULL,
    target_path TEXT NOT NULL,
    file_inode TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY(rule_id, target_path),
    FOREIGN KEY(rule_id) REFERENCES rename_rules(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_rename_applied_inode ON rename_applied(rule_id, file_inode);

CREATE TABLE IF NOT EXISTS emby_library (
    emby_series_id TEXT PRIMARY KEY,
    tmdb_id INTEGER,
    title TEXT NOT NULL,
    original_title TEXT NOT NULL DEFAULT '',
    year INTEGER,
    library_name TEXT NOT NULL DEFAULT '',
    library_code TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'tv',
    status TEXT NOT NULL DEFAULT '',
    path TEXT NOT NULL DEFAULT '',
    episode_count INTEGER NOT NULL DEFAULT 0,
    last_synced_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS emby_episodes (
    emby_series_id TEXT NOT NULL,
    season INTEGER NOT NULL,
    episode INTEGER NOT NULL,
    resolution TEXT NOT NULL DEFAULT '',
    is_hdr INTEGER NOT NULL DEFAULT 0,
    is_hfr INTEGER NOT NULL DEFAULT 0,
    path TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (emby_series_id, season, episode),
    FOREIGN KEY (emby_series_id) REFERENCES emby_library(emby_series_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS gap_ignores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    show_key TEXT NOT NULL,
    tmdb_id INTEGER,
    emby_series_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    season INTEGER NOT NULL DEFAULT 0,
    episode INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(show_key, season, episode)
);

CREATE INDEX IF NOT EXISTS idx_rss_items_feed_fetched ON rss_items(feed_id, fetched_at DESC);
CREATE INDEX IF NOT EXISTS idx_rss_items_tmdb ON rss_items(tmdb_id, tmdb_kind);
CREATE INDEX IF NOT EXISTS idx_downloads_tmdb ON download_records(tmdb_id, tmdb_kind);
CREATE INDEX IF NOT EXISTS idx_downloads_status ON download_records(status, cleanup_status);
CREATE INDEX IF NOT EXISTS idx_pending_ident_status ON pending_identifications(status);
CREATE INDEX IF NOT EXISTS idx_pending_ident_hash ON pending_identifications(torrent_hash);
CREATE INDEX IF NOT EXISTS idx_low_rating_status ON low_rating_alerts(status);
CREATE INDEX IF NOT EXISTS idx_emby_lib_tmdb ON emby_library(tmdb_id);

CREATE TABLE IF NOT EXISTS rss_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1,
    feed_ids_json TEXT NOT NULL DEFAULT '[]',
    must_contain TEXT NOT NULL DEFAULT '',
    must_not_contain TEXT NOT NULL DEFAULT '',
    use_regex INTEGER NOT NULL DEFAULT 0,
    min_size_gb REAL NOT NULL DEFAULT 0,
    max_size_gb REAL NOT NULL DEFAULT 0,
    qb_client TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    save_path TEXT NOT NULL DEFAULT '',
    add_paused INTEGER NOT NULL DEFAULT 0,
    skip_existing INTEGER NOT NULL DEFAULT 1,
    baseline_feeds_json TEXT NOT NULL DEFAULT '[]',
    last_matched_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rss_rule_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_id INTEGER NOT NULL,
    feed_id INTEGER NOT NULL,
    guid_key TEXT NOT NULL,
    torrent_hash TEXT NOT NULL DEFAULT '',
    raw_title TEXT NOT NULL,
    enclosure_bytes INTEGER NOT NULL DEFAULT 0,
    qb_client TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    save_path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK(status IN ('baseline', 'dry_run', 'pushed', 'skipped_dup', 'failed')),
    retry_count INTEGER NOT NULL DEFAULT 0,
    error_msg TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(rule_id, guid_key),
    FOREIGN KEY(rule_id) REFERENCES rss_rules(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_rss_rule_hist_hash ON rss_rule_history(qb_client, torrent_hash);
CREATE INDEX IF NOT EXISTS idx_rss_rule_hist_created ON rss_rule_history(created_at DESC);

CREATE TABLE IF NOT EXISTS gap_scan_records (
    tmdb_id INTEGER PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'ongoing' CHECK(state IN ('completed', 'missing', 'ongoing')),
    is_ended INTEGER NOT NULL DEFAULT 0,
    aired_count INTEGER NOT NULL DEFAULT 0,
    emby_count INTEGER NOT NULL DEFAULT 0,
    emby_max_season INTEGER NOT NULL DEFAULT 0,
    missing_count INTEGER NOT NULL DEFAULT 0,
    scanned_at TEXT NOT NULL,
    completed_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_gap_scan_records_state ON gap_scan_records(state);
