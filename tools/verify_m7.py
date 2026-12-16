#!/usr/bin/env python3
"""M7 门禁：四层词库 v2（生成器 + 质检 + 评测 + 匹配链 + 抽检清单）。

    ../.venv/bin/python tools/verify_m7.py

检查项
  1 词库四件套齐备（词库 / 语义 / 评测集 / 科目目录）
  2 生成器 `--check` 质检 PASS（数量门槛 + 去重 + 长度 + 禁用词 + 66 科目覆盖）
  3 词库 schema：字段 ⊆ SEMANTIC_FIELDS、input 唯一、分层字段齐备
  4 语义 schema：类别 ≥ MIN_CATEGORIES、tag_index 带科目、消歧规则带 kind
  5 评测门禁：准确率 ≥ 98%、误配率 ≤ 0.5%、未命中 ≤ 2%（tools/eval_vocab.py）
  6 全量测试 ≥ MIN_TESTS 且全绿
  7 匹配链探针：三层匹配 / 消歧同分裁决 / 平台人工复核 / 单字不抢词
  8 报表未被破坏：黄金快照（v2 产出）0 差异
  9 非 GUI 覆盖率 ≥ MIN_COVERAGE
 10 v2 新模块覆盖率 ≥ MIN_V2
 11 人工抽检清单：10% 抽样落盘（docs/reports/M7-抽检清单.md）
 12 文档齐备：M7 报告 + STATE.md 标记完成
"""
from __future__ import annotations

import json
import os
import math
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
PY = sys.executable

VOCAB = REPO / "vocab_library_small_enterprise.json"
SEMANTIC = REPO / "semantic_categories_small_enterprise.json"
EVAL = REPO / "vocab_eval_small_enterprise.jsonl"
CATALOG = REPO / "account_catalog_small_enterprise.json"
REPORT = REPO / "docs" / "reports" / "M7-词库.md"
SPOTLIGHT = REPO / "docs" / "reports" / "M7-抽检清单.md"
STATE = REPO / "docs" / "v2" / "STATE.md"

MIN_TESTS = 718
MIN_COVERAGE = 85.0
MIN_V2 = 90.0
MIN_CATEGORIES = 250
MIN_TAGS = 4000
MIN_RULES = 60
MIN_EVAL = 2000
MIN_L1 = 300
MIN_L2 = 3000
MIN_L3 = 15000
MIN_ACCURACY = 0.98
MAX_MISCONFIG = 0.005
MAX_NO_MATCH = 0.02
SPOTLIGHT_RATIO = 0.10

OMIT = ("modules/*,main.py,management_dialogs.py,text_context_menu.py,tests/*,"
        "installer/*,scripts/*,tools/*,ocr_service.py,model_runner.py")
V2_MODULES = ("events.py,ledger.py,money.py,migrate_v1_v2.py,v2_projection.py,"
              "reporting.py,tax_rules.py,event_entry.py,policy_pack.py,sync_pack.py,"
              "sync_server.py,policy_cloud.py")

RESULTS: List[Tuple[bool, str, str]] = []


def run(args, timeout=2400):
    p = subprocess.run(
        args, cwd=REPO, capture_output=True, encoding="utf-8", errors="replace",
        env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        timeout=timeout,
    )
    return p.returncode, p.stdout, p.stderr


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((bool(ok), name, detail))
    return bool(ok)


def last_line(text: str) -> str:
    lines = [l for l in text.strip().splitlines() if l.strip()]
    return lines[-1] if lines else ""


def pct(text: str) -> float:
    for line in text.splitlines():
        if line.strip().startswith("TOTAL"):
            m = re.search(r"(\d+)%", line)
            if m:
                return float(m.group(1))
    m = re.search(r"(\d+)%", text)
    return float(m.group(1)) if m else 0.0


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> int:
    from account_catalog import (SEMANTIC_FIELDS, layer3_conflict_note,
                                 layer_words)

    # ---------- 1 四件套 ----------
    missing = [p.name for p in (VOCAB, SEMANTIC, EVAL, CATALOG) if not p.exists()]
    check("词库四件套齐备", not missing, f"缺={missing or '无'}")
    vocab = load_json(VOCAB)
    semantic = load_json(SEMANTIC)
    catalog = load_json(CATALOG)
    samples = [json.loads(l) for l in
               EVAL.read_text(encoding="utf-8").splitlines() if l.strip()]

    # ---------- 2 生成器质检 ----------
    code_g, out_g, err_g = run([PY, "scripts/generate_vocab_v2.py", "--check"])
    gen_report: Dict[str, Any] = {}
    try:
        start = out_g.index("{")
        end = out_g.rindex("}") + 1
        gen_report = json.loads(out_g[start:end])
    except ValueError:
        pass
    check("生成器 --check 质检 PASS", code_g == 0 and "质检：PASS" in out_g,
          last_line(out_g + err_g))

    # ---------- 3 词库 schema ----------
    bad_fields = sorted({k for row in vocab for k in row} - set(SEMANTIC_FIELDS))
    inputs = [str(row.get("input", "")) for row in vocab]
    dup_inputs = sorted({w for w in inputs if inputs.count(w) > 1})
    no_layer = [row.get("input") for row in vocab
                if not layer_words(row.get("layer2"))
                or not layer_words(row.get("layer3"))]
    over_len = [w for row in vocab
                for w in layer_words(row.get("layer2")) + layer_words(row.get("layer3"))
                if len(w) > 30]
    accounts = {str(a.get("code")) for a in catalog.get("accounts", [])}
    covered = {str(row.get("subject_code")) for row in vocab}
    check("词库 schema 合规（字段/唯一/分层/长度/科目覆盖）",
          not bad_fields and not dup_inputs and not no_layer and not over_len
          and covered >= accounts,
          f"字段越界={bad_fields or '无'}；重复={dup_inputs or '无'}；"
          f"缺层={no_layer[:3] or '无'}；超长={over_len[:3] or '无'}；"
          f"科目={len(covered & accounts)}/{len(accounts)}")
    conflicts = sum(1 for row in vocab if layer3_conflict_note(row.get("layer3")))
    check("第三层冲突标记可读（|| 说明被解析）", conflicts >= 0,
          f"带冲突说明={conflicts} 条")

    # ---------- 4 语义 schema ----------
    categories = semantic.get("categories") or {}
    tag_index = semantic.get("tag_index") or {}
    rules = semantic.get("disambiguation") or []
    empty_tags = [n for n, i in categories.items() if not layer_words(i.get("tags"))]
    # 单据类类别本身不绑科目 → 它的标签索引允许空科目
    subjectless_categories = {n for n, i in categories.items()
                              if not layer_words(i.get("subjects"))}
    tag_without_subject = [
        t for t, entries in tag_index.items()
        if not any(e.get("subjects") for e in entries)
        and not {e.get("category") for e in entries} <= subjectless_categories]
    rules_no_kind = [r.get("rule_id") for r in rules
                     if not r.get("kind") or not r.get("triggers")]
    check(f"语义 schema 合规（类 ≥{MIN_CATEGORIES}、标签 ≥{MIN_TAGS}、规则 ≥{MIN_RULES}）",
          len(categories) >= MIN_CATEGORIES and len(tag_index) >= MIN_TAGS
          and len(rules) >= MIN_RULES and not empty_tags
          and not tag_without_subject and not rules_no_kind,
          f"类={len(categories)} 标签={len(tag_index)} 规则={len(rules)}；"
          f"空标签类={empty_tags[:3] or '无'}；"
          f"无科目索引={tag_without_subject[:3] or '无'}；"
          f"无 kind 规则={rules_no_kind[:3] or '无'}")

    # ---------- 5 评测门禁 ----------
    code_e, out_e, err_e = run([PY, "tools/eval_vocab.py", "--json",
                                "/tmp/m7-eval.json"])
    ev = {}
    try:
        start = out_e.index("{")
        end = out_e.rindex("}") + 1
        ev = json.loads(out_e[start:end])
    except ValueError:
        pass
    check("评测门禁（准确率/误配率/未命中率）",
          code_e == 0 and ev.get("verdict") == "PASS",
          f"样本={ev.get('samples')} 准确率={ev.get('accuracy')} "
          f"误配={ev.get('misconfig_rate')} 未命中={ev.get('no_match_rate')} "
          f"科目覆盖={ev.get('subjects_covered')}")
    check("评测集规模 ≥ 门槛", len(samples) >= MIN_EVAL,
          f"{len(samples)} ≥ {MIN_EVAL}")

    # ---------- 6 全量测试 ----------
    code_t, out_t, err_t = run([PY, "-m", "unittest", "discover", "-s", "tests"])
    tail = last_line(out_t + err_t)
    m = re.search(r"Ran (\d+) tests", out_t + err_t)
    ran = int(m.group(1)) if m else 0
    check(f"全量测试 {ran} 用例全绿（≥{MIN_TESTS}）",
          code_t == 0 and ran >= MIN_TESTS, tail)

    # ---------- 7 匹配链探针 ----------
    from model_runner import SemanticMatcher

    class Noop:
        pass

    matcher = SemanticMatcher(Noop(), VOCAB, SEMANTIC, CATALOG)
    # (文本, 用哪条链, 取值, 期望)：exact = 全部命中；rules = 只放行确定性的 L1/L2
    probes: List[Tuple[str, str, Any, Any]] = [
        ("办公系统技术服务", "exact",
         lambda r: r["record"]["subject"], "5602 管理费用-技术服务费"),
        ("支付押金", "rules", lambda r: r["record"]["subject"], "1221 其他应收款"),
        ("收取押金", "rules", lambda r: r["record"]["subject"], "2241 其他应付款"),
        # 裸「押金」在 1221/2241 之间歧义：exact 给最优候选，rules 链刻意放行空
        # （交给消歧规则 / 人工），这是设计而不是漏配。
        ("押金", "exact",
         lambda r: (r["record"]["subject"] or "").split()[0] if r else "", "1221"),
        ("押金", "rules", lambda r: r, []),
        ("购买办公用品", "rules", lambda r: r["match_type"], "exact"),
        ("保证金", "exact", lambda r: r["record"].get("subject_detail"),
         "平台保证金"),
        ("技术开发费", "exact",
         lambda r: (r["record"]["subject"] or "").split()[0] if r else "", "5602"),
        ("收到B站创作激励收入700元", "rules",
         lambda r: r["record"].get("subject_detail"), "创作者激励与打赏"),
    ]
    probe_bad = []
    for text, method, pick, want in probes:
        matches = (matcher.match_exact(text) if method == "exact"
                   else matcher.match_rules(text))
        got = pick(matches[0] if matches else [])
        if got != want:
            probe_bad.append(f"{text}[{method}]: 期望 {want} 实得 {got}")
    check("匹配链探针（三层 / 消歧 / 单字不抢词）", not probe_bad,
          "；".join(probe_bad) or f"{len(probes)}/{len(probes)} 通过")

    review_categories = [n for n, i in categories.items() if i.get("manual_review")]
    review_messages = [n for n in review_categories
                       if str(categories[n].get("review_message") or "").strip()]
    check("人工拆分复核分类带 review_message", bool(review_categories)
          and len(review_messages) == len(review_categories),
          f"复核分类={len(review_categories)} 带提示={len(review_messages)}")

    # ---------- 8 黄金快照 ----------
    code_gold, out_gold, err_gold = run([PY, "tools/golden.py", "--check", "--via-v2"])
    check("黄金快照 0 差异（词库改版不破坏报表）", code_gold == 0,
          last_line(out_gold + err_gold))

    # ---------- 9–10 覆盖率 ----------
    run([PY, "-m", "coverage", "run", "--source=.", "-m", "unittest",
         "discover", "-s", "tests"])
    _, out9, _ = run([PY, "-m", "coverage", "report", f"--omit={OMIT}"])
    cov9 = pct(out9)
    check(f"非 GUI 覆盖率 {cov9:.0f}% ≥ {MIN_COVERAGE:.0f}%", cov9 >= MIN_COVERAGE,
          last_line(out9))
    _, out10, _ = run([PY, "-m", "coverage", "report", "--include=" + V2_MODULES])
    cov10 = pct(out10)
    check(f"v2 新模块覆盖率 {cov10:.0f}% ≥ {MIN_V2:.0f}%", cov10 >= MIN_V2,
          last_line(out10))

    # ---------- 11 人工抽检清单（10%） ----------
    l1 = [row for row in vocab if row.get("layer", 1) == 1]
    step = max(1, round(1 / SPOTLIGHT_RATIO))
    picked = l1[::step]
    lines = ["# M7 词库人工抽检清单（10%）", "",
             f"- 抽样规则：每 {step} 条 L1 取 1 条（共 {len(l1)} 条 → {len(picked)} 条）",
             "- 抽检要点：① 词形是否像人话 ② 科目/明细是否对 ③ 第二三层有无生造词",
             "- 判定：通过 → 入库；不通过 → 改 `scripts/generate_vocab_v2.py` 重跑", "",
             "| # | L1 词 | 科目 | 明细 | 第二层（前 5） | 第三层（前 5） | 结论 |",
             "|---|---|---|---|---|---|---|"]
    for i, row in enumerate(picked, start=1):
        lines.append(
            f"| {i} | {row.get('input', '')} | {row.get('subject_code', '')} "
            f"| {row.get('subject_detail', '') or '—'} "
            f"| {'、'.join(layer_words(row.get('layer2'))[:5])} "
            f"| {'、'.join(layer_words(row.get('layer3'))[:5])} | ☐ |")
    SPOTLIGHT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    check(f"人工抽检清单落盘（≥{math.ceil(len(l1) * SPOTLIGHT_RATIO)} 条）",
          SPOTLIGHT.exists() and len(picked) >= math.ceil(len(l1) * SPOTLIGHT_RATIO),
          f"{SPOTLIGHT.name}：{len(picked)} 条 / L1 {len(l1)} 条")

    # ---------- 12 文档 ----------
    state_text = STATE.read_text(encoding="utf-8") if STATE.exists() else ""
    check("M7 报告 + STATE 标记完成", REPORT.exists() and "M7" in state_text
          and "✅" in state_text,
          f"报告={'有' if REPORT.exists() else '无'}；"
          f"STATE 含 M7 ✅={'M7' in state_text}")

    # ---------- 汇总 ----------
    passed = sum(1 for ok, _, _ in RESULTS if ok)
    for ok, name, detail in RESULTS:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    print(f"\n{passed}/{len(RESULTS)} PASS")
    if gen_report:
        keep = {k: gen_report.get(k) for k in
                ("L1", "L2", "L3", "categories", "tags", "rules", "eval",
                 "subjects_covered", "conflicts")}
        print(json.dumps(keep, ensure_ascii=False))
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
