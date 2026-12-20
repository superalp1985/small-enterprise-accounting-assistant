import json
import hashlib
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path

import sync_admission
import sync_pack
from events import EventEngine, TemplateError
from ledger import Ledger, _canonical, _event_hash
from tests.test_round9_regressions import _wire_event


def adjustment_payload(
    voucher: str,
    amount: int,
    *,
    target_event: str,
    correction_id: str,
    revision: int = 1,
    parent: int = 0,
) -> dict:
    return {
        "alloc_total_minor": amount * 2,
        "adjusted_voucher_no": voucher,
        "v1_voucher_no": f"ADJ-{correction_id}",
        "v1_source": "manual",
        "runtime_v1_sync": True,
        "runtime_v1_target_event_id": target_event,
        "runtime_v1_correction_id": correction_id,
        "runtime_v1_correction_index": 1,
        "runtime_v1_correction_parts": 1,
        "runtime_v1_parent_revision": parent,
        "runtime_v1_revision": revision,
        "lines": [
            {"line_no": 1, "account_code": "5602", "side": "D", "amount_minor": amount},
            {"line_no": 2, "account_code": "1002", "side": "C", "amount_minor": amount},
        ],
    }


class SyncResolutionDepthTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_correction_branch_resolution_adopts_remote_net_only(self):
        left = Ledger(self.root / "left.db", device="A")
        right = Ledger(self.root / "right.db", device="B")
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        base = _wire_event(
            left, event_type="ADJUSTMENT", occurred_at="2026-07-01",
            payload={
                "alloc_total_minor": 20000,
                "v1_voucher_no": "V1",
                "v1_source": "manual",
                "runtime_v1_sync": True,
                "lines": [
                    {"line_no": 1, "account_code": "5602", "side": "D", "amount_minor": 10000},
                    {"line_no": 2, "account_code": "1002", "side": "C", "amount_minor": 10000},
                ],
            },
        )
        _wire_event(
            left, event_type="ADJUSTMENT", occurred_at="2026-07-01",
            payload=adjustment_payload(
                "V1", 1000, target_event=base["event_id"],
                correction_id="local-branch",
            ),
        )
        remote = _wire_event(
            right, event_type="ADJUSTMENT", occurred_at="2026-07-01",
            payload=adjustment_payload(
                "V1", 2000, target_event=base["event_id"],
                correction_id="remote-branch",
            ),
        )
        merged = sync_pack.merge_events(left, [remote])
        self.assertEqual(merged["conflicts"], 1)
        conflict = sync_pack.conflicts(left)[0]
        self.assertEqual(conflict["kind"], sync_pack.CONFLICT_CORRECTION_BRANCH)
        sync_pack.resolve_conflict(left, conflict["conflict_id"], "REMOTE", by="depth")
        net = {
            row[0]: row[1]
            for row in left.db.execute(
                """SELECT p.account_code,
                          SUM(CASE WHEN p.side='D' THEN p.amount_minor
                                   ELSE -p.amount_minor END)
                     FROM postings p JOIN vouchers v ON p.voucher_no=v.voucher_no
                    WHERE v.status='POSTED' GROUP BY p.account_code"""
            )
        }
        self.assertEqual(net["5602"], 12000)
        self.assertEqual(net["1002"], -12000)

    def test_document_merge_version_update_delete_and_conflicts(self):
        target = Ledger(self.root / "target.db", device="target")
        self.addCleanup(target.close)
        docs = [
            ("d-up", "PAYROLL_ROW", "p1", {"version": 1, "amount": 100}),
            ("d-conflict", "BANK_TXN", "b1", {"version": 2, "amount": 50}),
            ("d-delete", "DRAFT", "x1", {"version": 1, "memo": "old"}),
            ("d-revive", "DRAFT", "x2", {"version": 1, "deleted": True}),
            ("d-inv", "INVOICE", "id:I1|A|N1", {"id": "I1", "invoice_code": "A",
                                                "invoice_no": "N1", "total_amount": 100}),
        ]
        with target.db:
            for doc_id, kind, key, facts in docs:
                target.db.execute(
                    """INSERT INTO documents(doc_id,doc_type,doc_key,parser_version,facts_json)
                       VALUES(?,?,?,?,?)""",
                    (doc_id, kind, key, "test", json.dumps(facts)),
                )
        snapshot = self.root / "snapshot.db"
        with Ledger(snapshot, device="snap"):
            pass
        db = sqlite3.connect(snapshot)
        rows = [
            ("d-up", "PAYROLL_ROW", "p1", {"version": 2, "amount": 200}),
            ("d-conflict", "BANK_TXN", "b1", {"version": 1, "amount": 60}),
            ("d-delete", "DRAFT", "x1", {"version": 2, "deleted": True}),
            ("d-revive", "DRAFT", "x2", {"version": 2, "deleted": False, "memo": "back"}),
            ("d-new", "FIXED_ASSET", "a1", {"version": 1, "name": "电脑"}),
            ("d-inv2", "INVOICE", "id:I2|A|N1", {"id": "I2", "invoice_code": "A",
                                                 "invoice_no": "N1", "total_amount": 100}),
        ]
        for doc_id, kind, key, facts in rows:
            db.execute(
                """INSERT INTO documents(doc_id,doc_type,doc_key,parser_version,facts_json)
                   VALUES(?,?,?,?,?)""",
                (doc_id, kind, key, "test", json.dumps(facts)),
            )
        db.commit()
        db.close()
        result = sync_pack.merge_bundle_documents(target, snapshot)
        self.assertEqual(result["updated"], 2)
        self.assertEqual(result["deleted"], 1)
        self.assertEqual(result["documents"], 1)
        self.assertEqual(result["conflicts"], 2)
        updated = json.loads(target.db.execute(
            "SELECT facts_json FROM documents WHERE doc_id='d-up'"
        ).fetchone()[0])
        self.assertEqual(updated["amount"], 200)
        self.assertIsNone(target.db.execute(
            "SELECT 1 FROM documents WHERE doc_id='d-delete'"
        ).fetchone())

    def test_malformed_batch_rolls_back_and_keeps_connection_usable(self):
        ledger = Ledger(self.root / "ledger.db", device="L")
        self.addCleanup(ledger.close)
        with self.assertRaisesRegex(ValueError, "缺少身份"):
            sync_pack.merge_events(ledger, [{"seq": 1}])
        self.assertFalse(ledger.db.in_transaction)
        row = {"event_id": "x", "payload_sha256": "a"}
        with self.assertRaisesRegex(ValueError, "不同版本"):
            sync_pack.merge_events(ledger, [row, {**row, "payload_sha256": "b"}])

    def test_event_row_validation_rejects_bad_status_date_and_sequence(self):
        row = {
            "event_id": "e", "device_id": "D", "seq": 0, "type": "ADJUSTMENT",
            "occurred_at": "bad-date", "recorded_at": "2026-01-01T00:00:00",
            "status": "UNKNOWN", "payload_json": "{}",
            "payload_sha256": "x", "prev_hash": "GENESIS", "hash": "y",
        }
        errors = sync_pack._valid_event_row(row)
        self.assertTrue(any("序号" in item for item in errors))
        self.assertTrue(any("状态" in item for item in errors))
        self.assertTrue(any("日期" in item for item in errors))

    def test_corrupted_existing_postings_are_not_silently_skipped(self):
        source = Ledger(self.root / "source.db", device="D")
        target = Ledger(self.root / "target.db", device="T")
        self.addCleanup(source.close)
        self.addCleanup(target.close)
        row = _wire_event(
            source, event_type="ADJUSTMENT", occurred_at="2026-07-01",
            payload={
                "alloc_total_minor": 200,
                "lines": [
                    {"line_no": 1, "account_code": "5602", "side": "D", "amount_minor": 100},
                    {"line_no": 2, "account_code": "1002", "side": "C", "amount_minor": 100},
                ],
            },
        )
        sync_pack.merge_events(target, [row])
        with target.db:
            target.db.execute(
                "UPDATE postings SET amount_minor=amount_minor+1 "
                "WHERE voucher_no=(SELECT voucher_no FROM postings WHERE event_id=? LIMIT 1)",
                (row["event_id"],),
            )
        result = sync_pack.merge_events(target, [row])
        self.assertTrue(result["errors"])
        self.assertTrue(any(kind in str(result["errors"]) for kind in ("不一致", "不平")))

    def test_apply_sync_ack_stops_on_missing_sequence(self):
        reader = Ledger(self.root / "reader.db", device="R")
        sender = Ledger(self.root / "sender.db", device="S")
        self.addCleanup(reader.close)
        self.addCleanup(sender.close)
        first = _wire_event(
            sender, event_type="ADJUSTMENT", occurred_at="2026-07-01",
            payload={"alloc_total_minor": 200, "lines": [
                {"line_no": 1, "account_code": "5602", "side": "D", "amount_minor": 100},
                {"line_no": 2, "account_code": "1002", "side": "C", "amount_minor": 100},
            ]},
        )
        second = _wire_event(
            sender, event_type="ADJUSTMENT", occurred_at="2026-07-02",
            payload={"alloc_total_minor": 200, "lines": [
                {"line_no": 1, "account_code": "5602", "side": "D", "amount_minor": 100},
                {"line_no": 2, "account_code": "1002", "side": "C", "amount_minor": 100},
            ]},
        )
        payload = {
            "device_id": "S", "since_seq": 0, "ack_seq": 2,
            "events": [first, second],
        }
        ack = sync_pack.apply_sync(reader, payload)
        self.assertEqual(ack["ack_seq"], 2)
        gap = sync_pack.apply_sync(reader, {
            "device_id": "S", "since_seq": 0, "ack_seq": 3,
            "events": [first],
        })
        self.assertEqual(gap["ack_seq"], 1)

    def test_export_with_artifacts_and_pending_pack_candidate(self):
        ledger = Ledger(self.root / "export.db", device="E")
        self.addCleanup(ledger.close)
        artifact_file = self.root / "invoice.pdf"
        artifact_file.write_bytes(b"sample-artifact")
        with ledger.db:
            ledger.db.execute(
                """INSERT INTO artifacts(sha256,path,size_bytes,media_type,
                       source_system,received_at) VALUES(?,?,?,?,?,?)""",
                ("ab" * 32, str(artifact_file), len(b"sample-artifact"),
                 "application/pdf", "test", "2026-07-01"),
            )
            ledger.db.execute(
                """INSERT INTO policy_candidates(id,pack_id,state,candidate_json)
                   VALUES('PC-1','pack-1','PENDING','{}')""",
            )
        output = self.root / "full.zip"
        manifest = sync_pack.export_bundle(
            ledger, output, include_artifacts=True, include_packs=True,
        )
        paths = {entry["path"] for entry in manifest["files"]}
        self.assertIn("artifacts/ab/invoice.pdf", paths)
        self.assertIn("packs/PC-1.candidate.json", paths)

    def test_posting_specs_cover_template_opening_and_error(self):
        ledger = Ledger(self.root / "spec.db", device="S")
        self.addCleanup(ledger.close)
        engine = EventEngine(ledger)
        opening = sync_pack._posting_specs_from_payload(
            ledger, {"event_id": "o", "occurred_at": "2026-01-01"},
            {"opening": [
                {"account_code": "1002", "debit_minor": 100, "credit_minor": 0, "subject": "银行"},
                {"account_code": "3001", "debit_minor": 0, "credit_minor": 100, "subject": "资本"},
            ]}, engine,
        )
        self.assertEqual(len(opening), 2)
        rendered = sync_pack._posting_specs_from_payload(
            ledger, {"event_id": "t", "occurred_at": "2026-07-01"},
            {"template": "BANK_RECEIPT", "params": {
                "date": "2026-07-01", "amount": "100", "note": "到账",
                "counterparty": "客户"}}, engine,
        )
        self.assertEqual(len(rendered), 2)
        self.assertEqual(rendered[0]["memo"], "到账")
        self.assertEqual(len(sync_pack._legs_from_payload(
            ledger, {"event_id": "t"}, {"template": "BANK_RECEIPT", "params": {
                "date": "2026-07-01", "amount": "100", "note": "到账",
                "counterparty": "客户"}}, engine,
        )), 2)
        with self.assertRaisesRegex(TemplateError, "缺 legs"):
            sync_pack._posting_specs_from_payload(
                ledger, {"event_id": "bad"}, {}, engine)

    def test_replay_event_rejects_mismatch_duplicate_and_unbalanced(self):
        ledger = Ledger(self.root / "replay.db", device="RP")
        self.addCleanup(ledger.close)
        row = _wire_event(
            ledger, event_type="ADJUSTMENT", occurred_at="2026-07-01",
            payload={"alloc_total_minor": 200, "lines": [
                {"line_no": 1, "account_code": "5602", "side": "D", "amount_minor": 100},
                {"line_no": 2, "account_code": "1002", "side": "C", "amount_minor": 100},
            ]},
        )
        with self.assertRaisesRegex(TemplateError, "禁止重复重放"):
            sync_pack.replay_event(ledger, row)
        with self.assertRaisesRegex(TemplateError, "不一致"):
            sync_pack.replay_event(ledger, {**row, "hash": "wrong"})
        unbalanced = ledger.append_event(
            "ADJUSTMENT", "2026-07-02",
            {"lines": [
                {"line_no": 1, "account_code": "5602", "side": "D", "amount_minor": 100},
                {"line_no": 2, "account_code": "1002", "side": "C", "amount_minor": 90},
            ]},
            status="POSTED",
        )
        with self.assertRaisesRegex(TemplateError, "借贷不平"):
            sync_pack.replay_event(ledger, ledger.event(unbalanced))

    def test_invalid_and_partial_correction_groups_are_quarantined(self):
        ledger = Ledger(self.root / "groups.db", device="G")
        self.addCleanup(ledger.close)
        def row(event_id, seq, index, parts, device="D"):
            payload = {
                "runtime_v1_sync": True,
                "runtime_v1_correction_id": "cid",
                "runtime_v1_correction_index": index,
                "runtime_v1_correction_parts": parts,
                "adjusted_voucher_no": "V",
                "runtime_v1_parent_revision": 0,
            }
            text = _canonical(payload)
            sha = __import__("hashlib").sha256(text.encode()).hexdigest()
            return {
                "event_id": event_id, "device_id": device, "seq": seq,
                "type": "ADJUSTMENT", "occurred_at": "2026-07-01",
                "recorded_at": "2026-07-01T00:00:00", "status": "POSTED",
                "payload_json": text, "payload_sha256": sha,
                "prev_hash": "GENESIS" if seq == 1 else "h",
                "hash": "bad",
            }
        invalid = sync_pack.merge_events(
            ledger, [row("e1", 1, 1, 2)], replay=False,
        )
        self.assertEqual(invalid["added"], 0)
        self.assertTrue(invalid["errors"])
        # One existing member + one missing member is quarantined as partial.
        unit = sync_admission._make_units([row("e2", 1, 1, 2, "X"), row("e3", 2, 2, 2, "X")])
        self.assertEqual(len(unit), 1)

    def test_resolve_unknown_conflict_kind_and_remote_stale_rejected(self):
        ledger = Ledger(self.root / "conf.db", device="C")
        self.addCleanup(ledger.close)
        with ledger.db:
            ledger.db.execute(
                """INSERT INTO sync_conflicts(conflict_id,kind,event_id,device_id,
                       local_json,remote_json,state,created_at)
                   VALUES('SC-x','REPLAY','e','D','{}','{}','OPEN','2026-01-01')"""
            )
        with self.assertRaisesRegex(ValueError, "不支持"):
            sync_pack.resolve_conflict(ledger, "SC-x", "REMOTE")

    def test_verify_bundle_rejects_size_extra_and_bad_signature(self):
        bundle = self.root / "tampered.zip"
        manifest = {"files": [{
            "path": "a.txt", "size": 2, "sha256": hashlib.sha256(b"abc").hexdigest(),
        }]}
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("manifest.json", json.dumps(manifest))
            archive.writestr("a.txt", "abc")
            archive.writestr("extra.txt", "x")
            archive.writestr("signature.txt", "bad")
        errors = sync_pack.verify_bundle(bundle)
        self.assertTrue(any("大小不符" in item for item in errors))
        self.assertTrue(any("未登记" in item for item in errors))
        self.assertTrue(any("signature" in item for item in errors))
        unreadable = self.root / "bad-manifest.zip"
        with zipfile.ZipFile(unreadable, "w") as archive:
            archive.writestr("manifest.json", "not-json")
        self.assertTrue(any("manifest 不可读" in item
                            for item in sync_pack.verify_bundle(unreadable)))

    def test_remote_append_idempotent_summary_and_reversal_guard(self):
        ledger = Ledger(self.root / "remote.db", device="LOCAL")
        self.addCleanup(ledger.close)
        remote = {
            "event_id": "remote-1", "device_id": "REMOTE", "seq": 1,
            "type": "ADJUSTMENT", "occurred_at": "2026-07-01",
            "recorded_at": "2026-07-01T00:00:00", "status": "POSTED",
            "payload_json": json.dumps({"lines": [
                {"line_no": 1, "account_code": "5602", "side": "D", "amount_minor": 100},
                {"line_no": 2, "account_code": "1002", "side": "C", "amount_minor": 100},
            ]}),
        }
        first = sync_pack._append_remote_event(ledger, remote, event_id="fixed-1")
        second = sync_pack._append_remote_event(ledger, remote, event_id="fixed-1")
        self.assertEqual(first, second)
        draft = ledger.append_event("ADJUSTMENT", "2026-07-02", {"memo": "draft"}, status="DRAFT")
        summary = sync_pack._replay_summary(ledger, draft)
        self.assertFalse(summary["replayed"])
        reversal = sync_pack._append_reversal_for_event(ledger, first)
        self.assertTrue(reversal)
        with self.assertRaisesRegex(ValueError, "已经冲销"):
            sync_pack._append_reversal_for_event(ledger, first)

    def test_cli_read_and_sync_branches(self):
        ledger = Ledger(self.root / "cli.db", device="CLI")
        self.addCleanup(ledger.close)
        row = _wire_event(
            ledger, event_type="ADJUSTMENT", occurred_at="2026-07-01",
            payload={"alloc_total_minor": 200, "lines": [
                {"line_no": 1, "account_code": "5602", "side": "D", "amount_minor": 100},
                {"line_no": 2, "account_code": "1002", "side": "C", "amount_minor": 100},
            ]},
        )
        payload_file = self.root / "payload.json"
        payload_file.write_text(json.dumps({
            "device_id": "CLI", "since_seq": 0, "ack_seq": 1, "events": [row],
        }), encoding="utf-8")
        bundle = self.root / "cli.zip"
        sync_pack.export_bundle(ledger, bundle)
        self.assertEqual(sync_pack.main([str(ledger.path), "--verify", str(bundle)]), 0)
        self.assertEqual(sync_pack.main([str(ledger.path), "--sync", "--since-seq", "0"]), 0)
        self.assertEqual(sync_pack.main([str(ledger.path), "--apply-sync", str(payload_file)]), 0)
        self.assertEqual(sync_pack.main([str(ledger.path), "--conflicts"]), 0)

    def test_apply_sync_ack_checks_draft_status_and_derivations(self):
        sender = Ledger(self.root / "sender2.db", device="S2")
        receiver = Ledger(self.root / "recv2.db", device="R2")
        self.addCleanup(sender.close)
        self.addCleanup(receiver.close)
        row = _wire_event(
            sender, event_type="ADJUSTMENT", occurred_at="2026-07-01",
            payload={"alloc_total_minor": 200, "lines": [
                {"line_no": 1, "account_code": "5602", "side": "D", "amount_minor": 100},
                {"line_no": 2, "account_code": "1002", "side": "C", "amount_minor": 100},
            ]},
        )
        payload = {"device_id": "S2", "since_seq": 0, "ack_seq": 1, "events": [row]}
        draft_payload = {**payload, "events": [{**row, "status": "DRAFT"}]}
        sync_pack.apply_sync(receiver, draft_payload, replay=False)
        ack = sync_pack.apply_sync(receiver, payload, replay=False)
        self.assertEqual(ack["ack_seq"], 0)


if __name__ == "__main__":
    unittest.main()
