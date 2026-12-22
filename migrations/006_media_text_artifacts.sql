CREATE TABLE IF NOT EXISTS media_text_artifacts (
  path String CODEC(ZSTD(1)),
  extension LowCardinality(String),
  source_size UInt64,
  source_mtime_ns Int64,
  source_sha256 FixedString(64),
  content_size UInt64,
  content_sha256 FixedString(64),
  encoding LowCardinality(String),
  redacted UInt8,
  redactions UInt32,
  content String CODEC(ZSTD(3)),
  archive_version UInt64,
  archived_at DateTime64(3) DEFAULT now64(3)
) ENGINE = ReplacingMergeTree(archive_version)
ORDER BY path;
