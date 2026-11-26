-- name: ensure_table
CREATE TABLE IF NOT EXISTS candlestick_features (
    feature_ref TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    content_sha256 TEXT NOT NULL CHECK (length(content_sha256) = 64)
) WITHOUT ROWID

-- name: read_feature
SELECT payload, content_sha256 FROM candlestick_features WHERE feature_ref = ?

-- name: begin_write
BEGIN IMMEDIATE

-- name: commit_feature
INSERT INTO candlestick_features (feature_ref, payload, content_sha256)
VALUES (?, ?, ?)
ON CONFLICT (feature_ref) DO NOTHING
