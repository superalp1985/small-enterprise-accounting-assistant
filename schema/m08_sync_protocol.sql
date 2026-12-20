-- m08_sync_protocol.sql — 同步接收暂存、经济事项认领与冲突裁决幂等。
-- 暂存区不是正式账本：只有按来源设备连续、依赖满足且重放完成后才进入 events。

CREATE TABLE IF NOT EXISTS sync_inbox (
  event_id TEXT PRIMARY KEY,
  device_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  row_json TEXT NOT NULL,
  reason TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sync_inbox_device_seq
  ON sync_inbox(device_id, seq);

CREATE TABLE IF NOT EXISTS sync_economic_claims (
  claim_key TEXT PRIMARY KEY,
  event_id TEXT NOT NULL UNIQUE,
  device_id TEXT NOT NULL,
  claim_type TEXT NOT NULL,
  claim_json TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1,
  released_reason TEXT,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sync_claims_event
  ON sync_economic_claims(event_id);

CREATE TABLE IF NOT EXISTS sync_resolution_actions (
  action_key TEXT PRIMARY KEY,
  conflict_id TEXT NOT NULL,
  choice TEXT NOT NULL,
  reversal_event_id TEXT,
  replacement_event_id TEXT,
  detail_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);

-- Formal sequence-chain anchors for events that were intentionally skipped
-- because an identical economic event was already adopted after conflict
-- resolution.  They remain DRAFT (no postings) and are never replayed.
CREATE TABLE IF NOT EXISTS sync_suppressed_events (
  event_id TEXT PRIMARY KEY,
  device_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  payload_sha256 TEXT NOT NULL,
  reason TEXT NOT NULL,
  suppressed_at TEXT NOT NULL
);
