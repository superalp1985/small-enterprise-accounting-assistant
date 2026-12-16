-- m07_cloud_updates.sql — 云端政策、法律与语义词条候选的确认、应用、回滚和审计。

CREATE TABLE IF NOT EXISTS legal_references (
  reference_id TEXT PRIMARY KEY,
  doc_no TEXT NOT NULL,
  title TEXT NOT NULL,
  authority TEXT,
  category TEXT NOT NULL DEFAULT 'law',
  issued_at TEXT,
  effective_from TEXT,
  expires TEXT,
  url TEXT,
  summary TEXT,
  status TEXT NOT NULL DEFAULT 'ACTIVE',
  source TEXT NOT NULL DEFAULT 'cloud',
  version INTEGER NOT NULL DEFAULT 1,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_legal_refs_doc ON legal_references(doc_no);
CREATE INDEX IF NOT EXISTS idx_legal_refs_status ON legal_references(status);

CREATE TABLE IF NOT EXISTS cloud_update_candidates (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  summary TEXT NOT NULL DEFAULT '',
  candidate_json TEXT NOT NULL,
  diff_json TEXT NOT NULL DEFAULT '{}',
  evidence_json TEXT NOT NULL DEFAULT '[]',
  validation_json TEXT NOT NULL DEFAULT '{}',
  before_json TEXT NOT NULL DEFAULT '{}',
  result_json TEXT NOT NULL DEFAULT '{}',
  state TEXT NOT NULL DEFAULT 'PENDING',
  source TEXT NOT NULL DEFAULT 'cloud-api',
  model TEXT,
  created_at TEXT NOT NULL,
  decided_at TEXT,
  decided_by TEXT,
  reason TEXT,
  applied_at TEXT,
  rolled_back_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_cloud_updates_state ON cloud_update_candidates(state);
CREATE INDEX IF NOT EXISTS idx_cloud_updates_kind ON cloud_update_candidates(kind);

CREATE TABLE IF NOT EXISTS cloud_update_audit (
  audit_id TEXT PRIMARY KEY,
  candidate_id TEXT,
  action TEXT NOT NULL,
  actor TEXT NOT NULL,
  at TEXT NOT NULL,
  detail_json TEXT NOT NULL DEFAULT '{}',
  prev_hash TEXT NOT NULL,
  hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cloud_update_audit_candidate
  ON cloud_update_audit(candidate_id);
