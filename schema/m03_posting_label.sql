-- m03_posting_label.sql — 分录的呈现层保真字段（M3 报表层）
-- v1 的 ledger.json 里：
--   subject 可以是子科目名（"2221 应交税费-企业所得税"），丢掉会让科目余额表/总账少行；
--   id 被银行流水的 voucher_line_id 引用，丢掉会让现金流量分类回落成"未分类"。
-- 两者都是**呈现层事实**：金额、余额、追溯仍以 account_code + amount_minor + event_id 为准。
ALTER TABLE postings ADD COLUMN subject_label TEXT;
ALTER TABLE postings ADD COLUMN origin_id TEXT;
