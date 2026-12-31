CREATE TABLE IF NOT EXISTS media_ops_integrity_alias (
  run_id TEXT NOT NULL,
  item_id TEXT NOT NULL,
  identity TEXT NOT NULL,
  PRIMARY KEY(run_id, item_id),
  UNIQUE(identity, run_id),
  FOREIGN KEY(run_id, item_id) REFERENCES media_ops_items(run_id, item_id) ON DELETE CASCADE
) WITHOUT ROWID;
