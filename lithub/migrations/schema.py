"""Schema version 2 DDL and read-only legacy ``files`` view.

Every statement is kept as its own string (no ``executescript``): SQLite's
implicit commits around ``executescript`` would break the "all-or-nothing"
promise of the migration transaction.
"""
from __future__ import annotations

SCHEMA_VERSION = 2

#: Old ``files`` column order (kept byte-for-byte compatible in the view).
LEGACY_FILE_COLUMNS = (
    "id", "paper_id", "kind", "path", "rel_path", "sha256", "size", "mtime",
    "status", "created_at", "managed", "managed_name",
)

_ASSET_TABLES = [
    """
    CREATE TABLE assets (
        asset_id TEXT PRIMARY KEY,
        sha256 TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN
            ('pdf','md','image','layout','source_name','other')),
        size INTEGER NOT NULL CHECK(size >= 0),
        storage_rel TEXT,
        origin_path TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'unknown',
        status TEXT NOT NULL DEFAULT 'available'
            CHECK(status IN ('available','missing','error')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        mtime TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX idx_assets_sha256 ON assets(sha256)",
    "CREATE INDEX idx_assets_kind ON assets(kind)",
    """
    CREATE TABLE asset_origins (
        origin_id INTEGER PRIMARY KEY AUTOINCREMENT,
        asset_id TEXT NOT NULL REFERENCES assets(asset_id) ON DELETE CASCADE,
        origin_kind TEXT NOT NULL,
        path_raw TEXT NOT NULL,
        path_norm TEXT NOT NULL,
        is_primary INTEGER NOT NULL DEFAULT 0 CHECK(is_primary IN (0,1)),
        active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
        created_at TEXT NOT NULL,
        UNIQUE(asset_id, origin_kind, path_norm)
    )
    """,
    "CREATE INDEX idx_asset_origins_asset ON asset_origins(asset_id)",
    "CREATE INDEX idx_asset_origins_norm ON asset_origins(path_norm)",
    """
    CREATE TABLE paper_assets (
        link_id INTEGER PRIMARY KEY,
        legacy_file_id INTEGER UNIQUE,
        paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
        asset_id TEXT NOT NULL REFERENCES assets(asset_id),
        role TEXT NOT NULL CHECK(role IN
            ('primary','supplement','chapter','previous','other')),
        search_enabled INTEGER NOT NULL DEFAULT 0 CHECK(search_enabled IN (0,1)),
        status TEXT NOT NULL DEFAULT 'indexed'
            CHECK(status IN ('indexed','duplicate','ignored','superseded')),
        rel_path TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX idx_paper_assets_paper ON paper_assets(paper_id, asset_id, role)",
    "CREATE INDEX idx_paper_assets_asset ON paper_assets(asset_id)",
    """
    CREATE TABLE asset_components (
        parent_asset_id TEXT NOT NULL REFERENCES assets(asset_id) ON DELETE CASCADE,
        child_asset_id TEXT NOT NULL REFERENCES assets(asset_id),
        relation TEXT NOT NULL,
        ordinal INTEGER NOT NULL DEFAULT 0,
        relative_path TEXT NOT NULL,
        path_key TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY(parent_asset_id, relation, relative_path),
        UNIQUE(parent_asset_id, relation, path_key)
    )
    """,
    "CREATE INDEX idx_asset_components_child ON asset_components(child_asset_id)",
    """
    CREATE TABLE asset_operations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        caller_id TEXT NOT NULL DEFAULT '',
        operation_type TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        asset_id TEXT,
        link_id INTEGER,
        status TEXT NOT NULL DEFAULT 'done'
            CHECK(status IN ('pending','done','failed')),
        result_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        UNIQUE(caller_id, operation_type, idempotency_key)
    )
    """,
    "CREATE INDEX idx_asset_operations_asset ON asset_operations(asset_id)",
    "CREATE INDEX idx_asset_operations_link ON asset_operations(link_id)",
    """
    CREATE TABLE asset_index_state (
        asset_id TEXT PRIMARY KEY REFERENCES assets(asset_id) ON DELETE CASCADE,
        state TEXT NOT NULL DEFAULT 'pending'
            CHECK(state IN ('pending','indexed','stale','missing','error')),
        indexed_sha256 TEXT,
        indexed_at TEXT,
        body_sha256 TEXT NOT NULL DEFAULT '',
        body_chars INTEGER NOT NULL DEFAULT 0,
        error TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL,
        CHECK(state <> 'indexed' OR indexed_sha256 IS NOT NULL)
    )
    """,
    "CREATE INDEX idx_asset_index_state_state ON asset_index_state(state)",
    """
    CREATE TABLE paper_index_status (
        paper_id INTEGER PRIMARY KEY REFERENCES papers(id) ON DELETE CASCADE,
        metadata_status TEXT NOT NULL DEFAULT 'stale'
            CHECK(metadata_status IN ('indexed','stale','error')),
        body_status TEXT NOT NULL DEFAULT 'missing'
            CHECK(body_status IN ('missing','pending','stale','indexed',
                                  'partial','error')),
        metadata_error TEXT NOT NULL DEFAULT '',
        body_error TEXT NOT NULL DEFAULT '',
        last_error TEXT NOT NULL DEFAULT '',
        body_source_key TEXT NOT NULL DEFAULT '',
        body_sha256 TEXT NOT NULL DEFAULT '',
        body_chars INTEGER NOT NULL DEFAULT 0,
        metadata_updated_at TEXT,
        body_updated_at TEXT,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX idx_paper_index_status_body "
    "ON paper_index_status(body_status)",
    """
    CREATE TABLE schema_migrations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        migration_id TEXT UNIQUE NOT NULL,
        from_version INTEGER NOT NULL,
        to_version INTEGER NOT NULL,
        applied_at TEXT NOT NULL,
        backup_path TEXT,
        manifest_path TEXT,
        backup_sha256 TEXT,
        report_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    # 2.0-b1 API credentials: only SHA-256 token hashes are stored here;
    # plaintext owner tokens live exclusively in the DPAPI credential file.
    """
    CREATE TABLE IF NOT EXISTS api_clients (
        client_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        token_hash TEXT NOT NULL UNIQUE,
        scopes TEXT NOT NULL DEFAULT '[]',
        credential_type TEXT NOT NULL DEFAULT 'external_client'
            CHECK(credential_type IN ('desktop_owner','cli_owner','external_client')),
        created_at TEXT NOT NULL,
        last_used_at TEXT,
        revoked_at TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_api_clients_token_hash ON api_clients(token_hash)",
]

#: The view is a legacy compatibility surface.  Legacy rows come straight from
#: ``files_legacy`` (1:1, same id/columns); rows created through the AssetStore
#: after migration are synthesised from paper_assets + assets.  Superseded
#: histories stay in assets/paper_assets and do not masquerade as current files.
FILES_VIEW_SQL = """
CREATE VIEW files AS
SELECT l.id AS id,
       pa.paper_id AS paper_id,
       l.kind AS kind,
       l.path AS path,
       pa.rel_path AS rel_path,
       l.sha256 AS sha256,
       l.size AS size,
       l.mtime AS mtime,
       pa.status AS status,
       l.created_at AS created_at,
       l.managed AS managed,
       l.managed_name AS managed_name
FROM files_legacy l
JOIN paper_assets pa ON pa.legacy_file_id = l.id
WHERE pa.status <> 'superseded'
UNION ALL
SELECT COALESCE(pa.legacy_file_id, pa.link_id) AS id,
       pa.paper_id AS paper_id,
       a.kind AS kind,
       a.origin_path AS path,
       pa.rel_path AS rel_path,
       a.sha256 AS sha256,
       a.size AS size,
       a.mtime AS mtime,
       pa.status AS status,
       pa.created_at AS created_at,
       0 AS managed,
       NULL AS managed_name
FROM paper_assets pa
JOIN assets a ON a.asset_id = pa.asset_id
WHERE pa.legacy_file_id IS NULL
  AND pa.status <> 'superseded'
"""

FILES_LEGACY_SQL = """
CREATE TABLE files_legacy (
    id INTEGER PRIMARY KEY,
    paper_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    path TEXT NOT NULL,
    rel_path TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'indexed',
    created_at TEXT NOT NULL,
    managed INTEGER NOT NULL DEFAULT 0,
    managed_name TEXT
)
"""

_FILES_TRIGGER_SQL = [
    """
    CREATE TRIGGER files_readonly_insert
    INSTEAD OF INSERT ON files
    BEGIN
        SELECT RAISE(ABORT, 'files is a read-only legacy view; use AssetStore');
    END
    """,
    """
    CREATE TRIGGER files_readonly_update
    INSTEAD OF UPDATE ON files
    BEGIN
        SELECT RAISE(ABORT, 'files is a read-only legacy view; use AssetStore');
    END
    """,
    """
    CREATE TRIGGER files_readonly_delete
    INSTEAD OF DELETE ON files
    BEGIN
        SELECT RAISE(ABORT, 'files is a read-only legacy view; use AssetStore');
    END
    """,
]

DDL_STATEMENTS = _ASSET_TABLES + [FILES_VIEW_SQL] + _FILES_TRIGGER_SQL

SHADOW_STATEMENTS = _ASSET_TABLES
SWITCH_STATEMENTS = [FILES_VIEW_SQL] + _FILES_TRIGGER_SQL

VIEW_COLUMNS = ", ".join(LEGACY_FILE_COLUMNS)

#: 2.0-a.2 merge_log audit columns added explicitly by the v1 -> v2 migration
#: (old rows keep NULL/legacy values; history is never deleted).
MERGE_LOG_COLUMNS = {
    "snapshot_version": "INTEGER",
    "merge_algo_version": "INTEGER",
    "schema_version": "INTEGER",
    "snapshot_sha256": "TEXT",
}

#: 2.0-a.2 tag-link source metadata; old paper_tags links are backfilled with
#: source='legacy' (never 'merge').
PAPER_TAGS_COLUMNS = {
    "source": "TEXT NOT NULL DEFAULT 'legacy'",
    "source_ref": "TEXT",
}

#: Minimal support tables for very old v1 backups that predate some phases.
#: ``merge_log`` and ``paper_tags`` are declared with the v2 columns.
SUPPORT_TABLES_SQL = {
    "authors": """
        CREATE TABLE IF NOT EXISTS authors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL
        )
    """,
    "paper_authors": """
        CREATE TABLE IF NOT EXISTS paper_authors (
            paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
            author_id INTEGER NOT NULL REFERENCES authors(id) ON DELETE CASCADE,
            position INTEGER NOT NULL,
            PRIMARY KEY (paper_id, author_id)
        )
    """,
    "tags": """
        CREATE TABLE IF NOT EXISTS tags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL
        )
    """,
    "paper_tags": """
        CREATE TABLE IF NOT EXISTS paper_tags (
            paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
            tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
            source TEXT NOT NULL DEFAULT 'manual',
            source_ref TEXT,
            PRIMARY KEY (paper_id, tag_id)
        )
    """,
    "metadata_provenance": """
        CREATE TABLE IF NOT EXISTS metadata_provenance (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
            field TEXT NOT NULL,
            value TEXT,
            source TEXT NOT NULL,
            confidence REAL NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (paper_id, field)
        )
    """,
    "import_sources": """
        CREATE TABLE IF NOT EXISTS import_sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            root TEXT NOT NULL,
            scanned_at TEXT NOT NULL,
            papers_found INTEGER NOT NULL,
            files_indexed INTEGER NOT NULL,
            note TEXT NOT NULL DEFAULT ''
        )
    """,
    "jobs": """
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            paper_id INTEGER REFERENCES papers(id) ON DELETE SET NULL,
            status TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """,
    "paper_skips": """
        CREATE TABLE IF NOT EXISTS paper_skips (
            paper_id INTEGER PRIMARY KEY REFERENCES papers(id) ON DELETE CASCADE,
            kind TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT 'human',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """,
    "api_usage": """
        CREATE TABLE IF NOT EXISTS api_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            service TEXT NOT NULL,
            paper_id INTEGER,
            purpose TEXT NOT NULL DEFAULT '',
            called_at TEXT NOT NULL
        )
    """,
    "ai_runs": """
        CREATE TABLE IF NOT EXISTS ai_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paper_id INTEGER,
            kind TEXT NOT NULL,
            model TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            status TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT '',
            input_chars INTEGER NOT NULL DEFAULT 0,
            output_chars INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
    """,
    "ai_outputs": """
        CREATE TABLE IF NOT EXISTS ai_outputs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paper_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            content TEXT NOT NULL,
            model TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """,
    "merge_log": """
        CREATE TABLE IF NOT EXISTS merge_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            keep_id INTEGER NOT NULL,
            drop_id INTEGER NOT NULL,
            kept_folder TEXT NOT NULL,
            dropped_folder TEXT NOT NULL,
            snapshot TEXT NOT NULL,
            undone INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            snapshot_version INTEGER,
            merge_algo_version INTEGER,
            schema_version INTEGER,
            snapshot_sha256 TEXT
        )
    """,
    "groups": """
        CREATE TABLE IF NOT EXISTS groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            kind TEXT NOT NULL DEFAULT 'manual',
            criteria TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        )
    """,
    "paper_groups": """
        CREATE TABLE IF NOT EXISTS paper_groups (
            paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
            group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
            PRIMARY KEY (paper_id, group_id)
        )
    """,
    "api_clients": """
        CREATE TABLE IF NOT EXISTS api_clients (
            client_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            scopes TEXT NOT NULL DEFAULT '[]',
            credential_type TEXT NOT NULL DEFAULT 'external_client'
                CHECK(credential_type IN ('desktop_owner','cli_owner','external_client')),
            created_at TEXT NOT NULL,
            last_used_at TEXT,
            revoked_at TEXT
        )
    """,
}

#: 2.0-b2 persistent task center tables (schema stays version 2; existing v2
#: databases are patched explicitly by a backup-first migration).
TASK_TABLES = ("tasks", "task_items", "task_events", "task_artifacts")
TOOL_TABLES = ("tool_requests", "tool_invocations")

TASK_TABLE_DDL = {
    "tasks": """
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_type TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued'
                CHECK(status IN ('queued','running','awaiting_user',
                                 'succeeded','partial','failed','cancelled',
                                 'interrupted','expired')),
            worker_id TEXT,
            lease_until TEXT,
            heartbeat_at TEXT,
            cancel_requested INTEGER NOT NULL DEFAULT 0
                CHECK(cancel_requested IN (0,1)),
            cancel_requested_at TEXT,
            inspection_required INTEGER NOT NULL DEFAULT 0
                CHECK(inspection_required IN (0,1)),
            requires_inspection INTEGER NOT NULL DEFAULT 0
                CHECK(requires_inspection IN (0,1)),
            awaiting_since TEXT,
            awaiting_until TEXT,
            idempotency_key TEXT,
            params_json TEXT NOT NULL DEFAULT '{}',
            params_hash TEXT NOT NULL DEFAULT '',
            state_json TEXT NOT NULL DEFAULT '{}',
            result_json TEXT NOT NULL DEFAULT '{}',
            error_code TEXT NOT NULL DEFAULT '',
            error_message TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT '',
            retry_of_task_id INTEGER,
            legacy_job_id INTEGER,
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            updated_at TEXT NOT NULL
        )
    """,
    "task_items": """
        CREATE TABLE IF NOT EXISTS task_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            task_type TEXT NOT NULL,
            item_key TEXT NOT NULL,
            ordinal INTEGER NOT NULL DEFAULT 0,
            item_type TEXT NOT NULL DEFAULT '',
            paper_id INTEGER REFERENCES papers(id) ON DELETE SET NULL,
            status TEXT NOT NULL DEFAULT 'queued'
                CHECK(status IN ('queued','running','awaiting_user',
                                 'succeeded','failed','cancelled',
                                 'interrupted','expired')),
            outcome TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '',
            via TEXT NOT NULL DEFAULT '',
            attempts INTEGER NOT NULL DEFAULT 0,
            retry_count INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 3,
            idempotency_key TEXT NOT NULL DEFAULT '',
            inspection_required INTEGER NOT NULL DEFAULT 0
                CHECK(inspection_required IN (0,1)),
            active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
            result_json TEXT NOT NULL DEFAULT '{}',
            started_at TEXT,
            finished_at TEXT,
            updated_at TEXT NOT NULL,
            UNIQUE(task_id, item_key)
        )
    """,
    "task_events": """
        CREATE TABLE IF NOT EXISTS task_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            item_id INTEGER,
            ts TEXT NOT NULL,
            level TEXT NOT NULL DEFAULT 'info'
                CHECK(level IN ('info','warn','error')),
            event_type TEXT NOT NULL DEFAULT 'event',
            message TEXT NOT NULL DEFAULT '',
            data_json TEXT NOT NULL DEFAULT '{}'
        )
    """,
    "task_artifacts": """
        CREATE TABLE IF NOT EXISTS task_artifacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            item_id INTEGER,
            kind TEXT NOT NULL DEFAULT 'other',
            scope TEXT NOT NULL DEFAULT 'task_temp'
                CHECK(scope IN ('task_temp','manifest','log','report',
                                'final_asset','backup')),
            label TEXT NOT NULL DEFAULT '',
            path TEXT NOT NULL DEFAULT '',
            path_norm TEXT NOT NULL DEFAULT '',
            sha256 TEXT NOT NULL DEFAULT '',
            size INTEGER NOT NULL DEFAULT 0,
            asset_id TEXT,
            link_id INTEGER,
            paper_id INTEGER REFERENCES papers(id) ON DELETE SET NULL,
            state TEXT NOT NULL DEFAULT 'present'
                CHECK(state IN ('present','missing','cleaned')),
            created_at TEXT NOT NULL
        )
    """,
}

TOOL_TABLE_DDL = {
    "tool_requests": """
        CREATE TABLE IF NOT EXISTS tool_requests (
            request_id TEXT PRIMARY KEY,
            tool_name TEXT NOT NULL,
            canonical_args_json TEXT NOT NULL,
            canonical_args_hash TEXT NOT NULL,
            caller_id TEXT NOT NULL,
            credential_type TEXT NOT NULL
                CHECK(credential_type IN ('desktop_owner','cli_owner',
                                          'external_client')),
            status TEXT NOT NULL
                CHECK(status IN ('pending_confirmation','approved','executed',
                                 'rejected','expired','revoked')),
            preview_json TEXT NOT NULL DEFAULT '{}',
            expires_at TEXT NOT NULL,
            execution_token_hash TEXT,
            boot_id TEXT NOT NULL,
            confirmed_by TEXT,
            confirmation_source TEXT
                CHECK(confirmation_source IS NULL OR confirmation_source IN
                      ('local-ui','cli-tty','api-headless')),
            executor_caller_id TEXT,
            confirmation_proof_id TEXT,
            idempotency_key TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            confirmed_at TEXT,
            executed_at TEXT,
            rejected_at TEXT,
            revoked_at TEXT,
            reject_reason TEXT NOT NULL DEFAULT ''
        )
    """,
    "tool_invocations": """
        CREATE TABLE IF NOT EXISTS tool_invocations (
            invocation_id TEXT PRIMARY KEY,
            request_id TEXT,
            tool_name TEXT NOT NULL,
            caller_id TEXT NOT NULL,
            credential_type TEXT NOT NULL,
            confirmation_source TEXT,
            args_hash TEXT NOT NULL,
            args_summary_json TEXT NOT NULL DEFAULT '{}',
            outcome TEXT NOT NULL CHECK(outcome IN ('succeeded','failed','denied')),
            error_code TEXT NOT NULL DEFAULT '',
            error_message TEXT NOT NULL DEFAULT '',
            result_summary_json TEXT NOT NULL DEFAULT '{}',
            duration_ms INTEGER NOT NULL DEFAULT 0,
            boot_id TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """,
}

TASK_INDEXES = [
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_tasks_type_idem ON tasks(task_type, idempotency_key) "
    "WHERE idempotency_key IS NOT NULL AND idempotency_key <> ''",
    "CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_worker_lease ON tasks(worker_id, status, lease_until)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_legacy_job ON tasks(legacy_job_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_task_items_active_paper ON task_items(task_type, paper_id) "
    "WHERE active = 1 AND paper_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_task_items_task ON task_items(task_id, ordinal)",
    "CREATE INDEX IF NOT EXISTS idx_task_items_paper ON task_items(paper_id)",
    "CREATE INDEX IF NOT EXISTS idx_task_events_task ON task_events(task_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_task_artifacts_task ON task_artifacts(task_id, id)",
]

TOOL_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_tool_requests_status_expires "
    "ON tool_requests(status, expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_tool_requests_caller "
    "ON tool_requests(caller_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_tool_requests_boot "
    "ON tool_requests(boot_id, status)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_tool_requests_idem "
    "ON tool_requests(caller_id, tool_name, idempotency_key) "
    "WHERE idempotency_key IS NOT NULL AND idempotency_key <> ''",
    "CREATE INDEX IF NOT EXISTS idx_tool_invocations_request "
    "ON tool_invocations(request_id)",
    "CREATE INDEX IF NOT EXISTS idx_tool_invocations_tool "
    "ON tool_invocations(tool_name, created_at)",
]

TOOL_TRIGGERS = [
    "CREATE TRIGGER IF NOT EXISTS tool_invocations_no_update "
    "BEFORE UPDATE ON tool_invocations "
    "BEGIN SELECT RAISE(ABORT, 'tool_invocations is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS tool_invocations_no_delete "
    "BEFORE DELETE ON tool_invocations "
    "BEGIN SELECT RAISE(ABORT, 'tool_invocations is append-only'); END",
]

#: Backwards-compatible unions used by migration/patch helpers.
TASK_SCHEMA_SQL = (list(TASK_TABLE_DDL.values()) + list(TASK_INDEXES))
TOOL_SCHEMA_SQL = (list(TOOL_TABLE_DDL.values()) + list(TOOL_INDEXES)
                   + list(TOOL_TRIGGERS))
