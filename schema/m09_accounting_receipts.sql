CREATE TABLE IF NOT EXISTS pending_rule_base (
  rule_id TEXT NOT NULL, version INTEGER NOT NULL,
  baseline TEXT NOT NULL, explicit_body_json TEXT NOT NULL DEFAULT '{}',
  PRIMARY KEY(rule_id,version)
);
CREATE TABLE IF NOT EXISTS voucher_sequence (
  period TEXT PRIMARY KEY, last_number INTEGER NOT NULL
);
INSERT OR IGNORE INTO voucher_sequence(period,last_number)
SELECT period, MAX(CAST(substr(voucher_no,11) AS INTEGER)) FROM vouchers
WHERE substr(voucher_no,1,10)='V-'||period||'-'
  AND substr(voucher_no,11) NOT GLOB '*[^0-9]*' GROUP BY period;
CREATE TRIGGER IF NOT EXISTS track_voucher_number AFTER INSERT ON vouchers
WHEN substr(NEW.voucher_no,1,10)='V-'||NEW.period||'-'
 AND substr(NEW.voucher_no,11) NOT GLOB '*[^0-9]*'
BEGIN
  INSERT INTO voucher_sequence(period,last_number)
  VALUES(NEW.period,CAST(substr(NEW.voucher_no,11) AS INTEGER))
  ON CONFLICT(period) DO UPDATE SET last_number=max(last_number,excluded.last_number);
END;
