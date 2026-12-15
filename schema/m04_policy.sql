-- m04_policy.sql — M4 政策包：包体、候选、审计链
-- 幂等：ALTER 失败（列已存在）由 ledger._apply_schema 忽略。

ALTER TABLE policy_packs ADD COLUMN basis_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE policy_packs ADD COLUMN rules_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE policy_packs ADD COLUMN effective_from TEXT;
ALTER TABLE policy_packs ADD COLUMN effective_to TEXT;
ALTER TABLE policy_packs ADD COLUMN status TEXT NOT NULL DEFAULT 'IMPORTED';
ALTER TABLE policy_packs ADD COLUMN source TEXT NOT NULL DEFAULT 'offline';

ALTER TABLE policy_candidates ADD COLUMN candidate_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE policy_candidates ADD COLUMN errors_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE policy_candidates ADD COLUMN impact_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE policy_candidates ADD COLUMN created_at TEXT;
ALTER TABLE policy_candidates ADD COLUMN decided_at TEXT;
ALTER TABLE policy_candidates ADD COLUMN decided_by TEXT;
ALTER TABLE policy_candidates ADD COLUMN reason TEXT;

CREATE TABLE IF NOT EXISTS policy_audit (
  audit_id TEXT PRIMARY KEY,
  pack_id TEXT,
  action TEXT NOT NULL,          -- PROPOSE|CONFIRM|REJECT|APPLY|ROLLBACK|IMPORT
  actor TEXT NOT NULL,
  at TEXT NOT NULL,
  detail_json TEXT NOT NULL DEFAULT '{}',
  prev_hash TEXT NOT NULL,
  hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_policy_audit_pack ON policy_audit(pack_id);
CREATE INDEX IF NOT EXISTS idx_policy_audit_at ON policy_audit(at);
