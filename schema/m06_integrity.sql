-- m06_integrity.sql — database-level append-only guards for the event ledger.
-- Event content is immutable. The only allowed status transition is the
-- normal lifecycle transition DRAFT -> POSTED performed by Ledger.post_event.

CREATE TRIGGER IF NOT EXISTS events_no_delete
BEFORE DELETE ON events
BEGIN
  SELECT RAISE(ABORT, 'event ledger is append-only: DELETE is forbidden');
END;

CREATE TRIGGER IF NOT EXISTS events_content_immutable
BEFORE UPDATE OF event_id, device_id, seq, type, occurred_at, recorded_at,
                 source_artifact_sha256, source_doc_id, payload_json,
                 payload_sha256, prev_hash, hash
ON events
BEGIN
  SELECT RAISE(ABORT, 'event content is immutable; append an adjustment or reversal');
END;

CREATE TRIGGER IF NOT EXISTS events_status_transition
BEFORE UPDATE OF status ON events
WHEN NOT (OLD.status = 'DRAFT' AND NEW.status = 'POSTED')
  AND NOT (OLD.status = 'POSTED' AND NEW.status = 'POSTED')
BEGIN
  SELECT RAISE(ABORT, 'only DRAFT -> POSTED event transition is allowed');
END;
