CREATE TABLE IF NOT EXISTS media_ops_queue_controls (
  queue_name TEXT PRIMARY KEY,
  paused INTEGER NOT NULL DEFAULT 0,
  revision INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS media_ops_followups (
  scope TEXT NOT NULL,
  lane TEXT NOT NULL,
  generation INTEGER NOT NULL DEFAULT 1,
  state TEXT NOT NULL DEFAULT 'pending',
  reason TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY(scope, lane)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS media_ops_followups_ready
  ON media_ops_followups(lane,updated_at,scope) WHERE state='pending';

CREATE TABLE IF NOT EXISTS media_ops_runs (
  id TEXT PRIMARY KEY,
  task TEXT NOT NULL,
  queue_name TEXT NOT NULL DEFAULT 'default',
  priority INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL,
  phase TEXT NOT NULL DEFAULT '',
  current_item TEXT NOT NULL DEFAULT '',
  activity TEXT NOT NULL DEFAULT '',
  last_error TEXT NOT NULL DEFAULT '',
  replan_requested INTEGER NOT NULL DEFAULT 0,
  started_at TEXT NOT NULL,
  claimed_at TEXT NOT NULL DEFAULT '',
  finished_at TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS media_ops_run_steps (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL REFERENCES media_ops_runs(id) ON DELETE CASCADE,
  sequence INTEGER NOT NULL,
  phase TEXT NOT NULL,
  status TEXT NOT NULL,
  current_item TEXT NOT NULL DEFAULT '',
  activity TEXT NOT NULL DEFAULT '',
  last_error TEXT NOT NULL DEFAULT '',
  started_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  finished_at TEXT NOT NULL DEFAULT '',
  elapsed_ms INTEGER NOT NULL DEFAULT 0,
  UNIQUE (run_id, sequence)
);

CREATE TABLE IF NOT EXISTS media_ops_items (
  run_id TEXT NOT NULL REFERENCES media_ops_runs(id) ON DELETE CASCADE,
  item_id TEXT NOT NULL,
  title TEXT NOT NULL,
  state TEXT NOT NULL,
  source_path TEXT NOT NULL DEFAULT '',
  destination_path TEXT NOT NULL DEFAULT '',
  destination_scope TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL DEFAULT '',
  size_bytes INTEGER NOT NULL DEFAULT 0,
  file_modified_at INTEGER NOT NULL DEFAULT 0,
  payload_zlib BLOB NOT NULL DEFAULT X'',
  payload_sha256 TEXT NOT NULL DEFAULT '',
  queue_name TEXT NOT NULL DEFAULT '',
  activity TEXT NOT NULL DEFAULT '',
  active_started_at TEXT NOT NULL DEFAULT '',
  finished_at TEXT NOT NULL DEFAULT '',
  elapsed_ms INTEGER NOT NULL DEFAULT 0,
  media_seconds REAL NOT NULL DEFAULT 0,
  speed_x REAL NOT NULL DEFAULT 0,
  reason TEXT NOT NULL DEFAULT '',
  error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (run_id, item_id)
);

CREATE TABLE IF NOT EXISTS media_ops_integrity_alias (
  run_id TEXT NOT NULL,
  item_id TEXT NOT NULL,
  identity TEXT NOT NULL,
  PRIMARY KEY(run_id, item_id),
  UNIQUE(identity, run_id),
  FOREIGN KEY(run_id, item_id) REFERENCES media_ops_items(run_id, item_id) ON DELETE CASCADE
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS media_ops_integrity_priority (
  run_id TEXT NOT NULL,
  item_id TEXT NOT NULL,
  PRIMARY KEY(run_id, item_id),
  FOREIGN KEY(run_id, item_id) REFERENCES media_ops_items(run_id, item_id) ON DELETE CASCADE
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS media_ops_moves (
  run_id TEXT NOT NULL,
  item_id TEXT NOT NULL,
  source_path TEXT NOT NULL,
  destination_path TEXT NOT NULL,
  destination_scope TEXT NOT NULL DEFAULT '',
  indexed INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  PRIMARY KEY (run_id, item_id),
  FOREIGN KEY (run_id, item_id) REFERENCES media_ops_items(run_id, item_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS media_ops_runs_updated ON media_ops_runs(updated_at DESC);
CREATE INDEX IF NOT EXISTS media_ops_run_steps_run ON media_ops_run_steps(run_id, sequence);
CREATE INDEX IF NOT EXISTS media_ops_items_state ON media_ops_items(run_id, state, updated_at DESC);
CREATE INDEX IF NOT EXISTS media_ops_moves_pending ON media_ops_moves(indexed, created_at);

CREATE TABLE IF NOT EXISTS media_ops_deletes (
  run_id TEXT NOT NULL,
  item_id TEXT NOT NULL,
  source_path TEXT NOT NULL,
  indexed INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  PRIMARY KEY (run_id, item_id),
  FOREIGN KEY (run_id, item_id) REFERENCES media_ops_items(run_id, item_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS media_ops_deletes_pending ON media_ops_deletes(indexed, created_at);

CREATE TABLE IF NOT EXISTS media_ops_path_changes (
  run_id TEXT NOT NULL,
  item_id TEXT NOT NULL,
  change_index INTEGER NOT NULL,
  source_path TEXT NOT NULL,
  destination_path TEXT NOT NULL DEFAULT '',
  destination_scope TEXT NOT NULL,
  indexed INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  PRIMARY KEY (run_id, item_id, change_index),
  FOREIGN KEY (run_id, item_id) REFERENCES media_ops_items(run_id, item_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS media_ops_path_changes_pending ON media_ops_path_changes(indexed, created_at);
