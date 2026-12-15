-- M2：差异队列（differences）
-- 事件/分录/税务/政策四类差异的统一入口；状态机 OPEN → RESOLVED / IGNORED / ESCALATED。
CREATE TABLE IF NOT EXISTS differences (
  diff_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,                 -- ROUNDING|TAX|MATCH|POLICY|MANUAL
  ref_event TEXT,
  ref_voucher TEXT,
  ref_doc TEXT,
  severity TEXT NOT NULL DEFAULT 'WARN',   -- INFO|WARN|BLOCK
  status TEXT NOT NULL DEFAULT 'OPEN',     -- OPEN|RESOLVED|IGNORED|ESCALATED
  expected_minor INTEGER,
  actual_minor INTEGER,
  delta_minor INTEGER,
  payload_json TEXT,
  resolution_json TEXT,
  created_at TEXT NOT NULL,
  resolved_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_differences_status ON differences(status, kind);
CREATE INDEX IF NOT EXISTS idx_differences_event ON differences(ref_event);
