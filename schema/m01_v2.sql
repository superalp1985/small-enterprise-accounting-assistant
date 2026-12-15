-- m01_v2.sql — v2.0 数据层（规范：docs/v2/01-数据模型.md）
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS artifacts (
  sha256 TEXT PRIMARY KEY,
  path TEXT NOT NULL,
  size_bytes INTEGER NOT NULL,
  media_type TEXT NOT NULL,
  source_system TEXT NOT NULL,
  received_at TEXT NOT NULL,
  signature_status TEXT NOT NULL DEFAULT 'NONE'
);

CREATE TABLE IF NOT EXISTS documents (
  doc_id TEXT PRIMARY KEY,
  artifact_sha256 TEXT REFERENCES artifacts(sha256),
  doc_type TEXT NOT NULL,
  doc_key TEXT NOT NULL,
  issuer TEXT,
  receiver TEXT,
  business_date TEXT,
  parser_version TEXT NOT NULL DEFAULT 'v2',
  facts_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS events (
  event_id TEXT PRIMARY KEY,
  device_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  type TEXT NOT NULL,
  occurred_at TEXT NOT NULL,
  recorded_at TEXT NOT NULL,
  status TEXT NOT NULL,
  source_artifact_sha256 TEXT,
  source_doc_id TEXT,
  payload_json TEXT NOT NULL,
  payload_sha256 TEXT NOT NULL,
  prev_hash TEXT NOT NULL,
  hash TEXT NOT NULL,
  UNIQUE(device_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_events_type ON events(type);
CREATE INDEX IF NOT EXISTS idx_events_occurred ON events(occurred_at);

CREATE TABLE IF NOT EXISTS event_links (
  from_event TEXT NOT NULL,
  to_event TEXT NOT NULL,
  link_type TEXT NOT NULL,
  rule_id TEXT,
  rule_version INTEGER,
  created_by TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY(from_event, to_event, link_type)
);

CREATE TABLE IF NOT EXISTS allocations (
  alloc_id TEXT PRIMARY KEY,
  event_id TEXT NOT NULL REFERENCES events(event_id),
  target_kind TEXT NOT NULL,
  target_id TEXT NOT NULL,
  amount_minor INTEGER NOT NULL,
  rule_id TEXT,
  rule_version INTEGER,
  rounding_event_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_alloc_event ON allocations(event_id);

CREATE TABLE IF NOT EXISTS vouchers (
  voucher_no TEXT PRIMARY KEY,
  voucher_date TEXT NOT NULL,
  period TEXT NOT NULL,
  source TEXT NOT NULL,
  status TEXT NOT NULL,
  reversal_of TEXT REFERENCES vouchers(voucher_no),
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS postings (
  posting_id TEXT PRIMARY KEY,
  voucher_no TEXT NOT NULL REFERENCES vouchers(voucher_no),
  line_no INTEGER NOT NULL,
  account_code TEXT NOT NULL,
  side TEXT NOT NULL CHECK(side IN ('D','C')),
  amount_minor INTEGER NOT NULL,
  event_id TEXT NOT NULL REFERENCES events(event_id),
  alloc_id TEXT REFERENCES allocations(alloc_id),
  memo TEXT,
  tax_period_key TEXT,
  cf_category TEXT,
  UNIQUE(voucher_no, line_no)
);
CREATE INDEX IF NOT EXISTS idx_postings_account_period ON postings(account_code);
CREATE INDEX IF NOT EXISTS idx_postings_event ON postings(event_id);

CREATE TABLE IF NOT EXISTS periods (
  period TEXT PRIMARY KEY,
  status TEXT NOT NULL DEFAULT 'OPEN',
  closed_at TEXT,
  closed_by TEXT
);

CREATE TABLE IF NOT EXISTS balances (
  account_code TEXT NOT NULL,
  period TEXT NOT NULL,
  opening_minor INTEGER NOT NULL,
  debit_minor INTEGER NOT NULL,
  credit_minor INTEGER NOT NULL,
  closing_minor INTEGER NOT NULL,
  PRIMARY KEY(account_code, period)
);

CREATE TABLE IF NOT EXISTS rules (
  rule_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  kind TEXT NOT NULL,
  effective_from TEXT NOT NULL,
  effective_to TEXT,
  status TEXT NOT NULL,
  body_json TEXT NOT NULL,
  pack_id TEXT,
  PRIMARY KEY(rule_id, version)
);

CREATE TABLE IF NOT EXISTS policy_packs (
  pack_id TEXT PRIMARY KEY,
  version TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  issued_at TEXT,
  applied_at TEXT,
  applied_by TEXT,
  notes TEXT,
  signature TEXT
);

CREATE TABLE IF NOT EXISTS policy_candidates (
  id TEXT PRIMARY KEY,
  pack_id TEXT,
  state TEXT NOT NULL,
  diff_json TEXT,
  source_refs TEXT
);

CREATE TABLE IF NOT EXISTS event_type_defs (
  code TEXT PRIMARY KEY,
  builtin INTEGER NOT NULL,
  name TEXT NOT NULL,
  template_json TEXT NOT NULL,
  version INTEGER NOT NULL,
  active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS migration_log (
  id TEXT PRIMARY KEY,
  from_version TEXT,
  to_version TEXT,
  run_at TEXT NOT NULL,
  result TEXT,
  backup_path TEXT
);

CREATE TABLE IF NOT EXISTS schema_meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
