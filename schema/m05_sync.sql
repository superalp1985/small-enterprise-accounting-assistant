-- m05_sync.sql — M5 迁移包与双向同步：冲突队列
-- 事件并集 + 重放；冲突落在事件层（凭证/余额/报表都是派生物）。

CREATE TABLE IF NOT EXISTS sync_conflicts (
  conflict_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,             -- PAYLOAD | PACK | SCHEMA | VOUCHER
  event_id TEXT,
  device_id TEXT,
  local_json TEXT NOT NULL DEFAULT '{}',
  remote_json TEXT NOT NULL DEFAULT '{}',
  state TEXT NOT NULL DEFAULT 'OPEN',      -- OPEN | RESOLVED | IGNORED
  resolution TEXT,
  resolved_by TEXT,
  created_at TEXT NOT NULL,
  resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_sync_conflicts_state ON sync_conflicts(state);
CREATE INDEX IF NOT EXISTS idx_sync_conflicts_event ON sync_conflicts(event_id);
