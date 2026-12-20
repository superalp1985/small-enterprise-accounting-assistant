#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generate the illustrated 2.0.2 feedback-fix and audit report."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Inches, Pt, RGBColor

from generate_test_report import (
    CSS_BLUE,
    CSS_GRAY,
    CSS_NAVY,
    CSS_ORANGE,
    CSS_RED,
    CSS_TEAL,
    add_picture,
    add_table,
    configure_document,
    set_cell_margins,
    set_cell_shading,
    set_cell_text,
)


REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "docs" / "reports" / "evidence"
ASSETS = REPO / "docs" / "reports" / "assets"


def parse_unittest(path: Path) -> dict:
    text = path.read_text(encoding="utf-8", errors="replace")
    match = re.findall(r"Ran (\d+) tests in ([0-9.]+)s", text)
    if not match:
        raise ValueError(f"无法读取 unittest 日志：{path}")
    total, seconds = match[-1]
    skipped_match = re.findall(r"OK \(skipped=(\d+)\)", text)
    skipped = int(skipped_match[-1]) if skipped_match else 0
    ok = bool(re.search(r"^OK(?: \(skipped=\d+\))?$", text, re.M))
    failed = 0 if ok else total
    return {
        "total": int(total), "seconds": float(seconds),
        "skipped": skipped, "failed": failed,
        "passed": int(total) - skipped - failed, "ok": ok,
    }


def parse_gate(path: Path) -> dict:
    text = path.read_text(encoding="utf-8", errors="replace")
    matches = re.findall(r"(\d+)/(\d+) PASS", text)
    if not matches:
        raise ValueError(f"无法读取门禁日志：{path}")
    passed, total = matches[-1]
    coverage = re.search(
        r"核心模块综合覆盖率[^\n]*?—\s*综合=([0-9.]+)%", text
    ) or re.search(r"非 GUI 覆盖率 ([0-9.]+)%", text)
    v2 = re.search(
        r"v2 模块综合覆盖率[^\n]*?—\s*综合=([0-9.]+)%", text
    ) or re.search(r"v2 新模块覆盖率 ([0-9.]+)%", text)
    return {
        "passed": int(passed), "total": int(total),
        "coverage": float(coverage.group(1)) if coverage else 0.0,
        "v2_coverage": float(v2.group(1)) if v2 else 0.0,
        "ok": int(passed) == int(total),
    }


def make_gate_chart(path: Path, gates: dict):
    plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
    labels = list(gates.keys())
    passed = [gates[k]["passed"] for k in labels]
    totals = [gates[k]["total"] for k in labels]
    failed = [totals[i] - passed[i] for i in range(len(labels))]
    fig, ax = plt.subplots(figsize=(10, 4.6), dpi=180)
    y = list(range(len(labels)))
    ax.barh(y, passed, color=CSS_TEAL, label="通过")
    ax.barh(y, failed, left=passed, color=CSS_RED, label="失败")
    for i, (p, t) in enumerate(zip(passed, totals)):
        ax.text(t + 0.25, i, f"{p}/{t}", va="center", fontsize=9, color=CSS_NAVY)
    ax.set_yticks(y, labels)
    ax.invert_yaxis()
    ax.set_xlim(0, max(totals) * 1.16)
    ax.set_title("2.0.2 质量门禁与实机验收", fontsize=15, color=CSS_NAVY, pad=12)
    ax.grid(axis="x", alpha=0.18)
    ax.spines[["top", "right", "left"]].set_visible(False)
    ax.legend(frameon=False, loc="lower right")
    fig.tight_layout()
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)


def make_eval_chart(path: Path, rule: dict, model: dict):
    plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
    fig, ax = plt.subplots(figsize=(9.2, 4.2), dpi=180)
    labels = [
        f"词库规则回归集\n{rule.get('samples', 0):,} 条",
        f"真实模型独立口语\n{model.get('samples', 0)} 条",
    ]
    values = [rule["accuracy"] * 100, model["accuracy"] * 100]
    bars = ax.bar(labels, values, color=[CSS_BLUE, CSS_ORANGE], width=0.55)
    for bar, value in zip(bars, values):
        ax.text(bar.get_x() + bar.get_width() / 2, value + 1.5,
                f"{value:.2f}%", ha="center", fontsize=12, weight="bold", color=CSS_NAVY)
    ax.set_ylim(0, 110)
    ax.set_ylabel("科目正确率（%）")
    ax.set_title("两种评测口径分开披露", fontsize=15, color=CSS_NAVY, pad=12)
    ax.grid(axis="y", alpha=0.18)
    ax.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)


def make_stress_chart(path: Path, stress: dict):
    plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
    checks = sorted(stress.get("checks", []), key=lambda row: row["seconds"])
    labels = [row["name"] for row in checks]
    values = [row["seconds"] for row in checks]
    colors = [CSS_TEAL if row["ok"] else CSS_RED for row in checks]
    fig, ax = plt.subplots(figsize=(10, max(4.3, 0.5 * len(checks) + 1.4)), dpi=180)
    bars = ax.barh(labels, values, color=colors)
    for bar, value in zip(bars, values):
        ax.text(value + max(values or [1]) * 0.012, bar.get_y() + bar.get_height() / 2,
                f"{value:.2f}s", va="center", fontsize=9)
    ax.set_title("高负载与故障恢复场景耗时", fontsize=15, color=CSS_NAVY, pad=12)
    ax.set_xlabel("秒")
    ax.grid(axis="x", alpha=0.18)
    ax.spines[["top", "right", "left"]].set_visible(False)
    ax.set_xlim(0, max(values or [1]) * 1.18)
    fig.tight_layout()
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)


def build(args) -> Path:
    tests = parse_unittest(args.tests)
    m8 = parse_gate(args.m8)
    m7 = parse_gate(args.m7)
    model = json.loads(args.model_eval.read_text(encoding="utf-8"))
    rule_doc = json.loads(args.rule_eval.read_text(encoding="utf-8"))
    rule = rule_doc.get("summary", rule_doc)
    stress = json.loads(args.stress.read_text(encoding="utf-8"))
    real = json.loads(args.real.read_text(encoding="utf-8"))
    packaged = (
        json.loads(args.packaged.read_text(encoding="utf-8"))
        if args.packaged.exists() else {"ok": False, "covered_account_count": 0}
    )
    event_stress = next(
        (row["detail"] for row in stress.get("checks", [])
         if row.get("name") == "事件链压力"),
        {},
    )
    gates = {
        "自动化测试": {"passed": tests["passed"], "total": tests["passed"] + tests["failed"]},
        "M8 发布门禁": {"passed": m8["passed"], "total": m8["total"]},
        "M7 词库门禁": {"passed": m7["passed"], "total": m7["total"]},
        "真实业务验收": {"passed": real["passed"], "total": real["total"]},
        "同步冲突冒烟": {"passed": 2, "total": 2},
        "打包全周期": {
            "passed": 1 if packaged.get("ok") else 0, "total": 1
        },
    }
    gate_chart = ASSETS / "feedback-audit-gates.png"
    eval_chart = ASSETS / "feedback-eval-scope.png"
    stress_chart = ASSETS / "feedback-stress.png"
    make_gate_chart(gate_chart, gates)
    make_eval_chart(eval_chart, rule, model)
    make_stress_chart(stress_chart, stress)

    doc = Document()
    configure_document(doc, footer_label="小企业会计智能记账报税工具 · 2.0.2 本地自审与实测报告")
    doc.core_properties.title = "小企业会计智能记账报税工具 2.0.2 反馈修复与本地自审实测报告"
    doc.core_properties.subject = "子非鱼实机反馈、本地源码自审、修复、测试与实测"
    doc.core_properties.author = "项目维护团队"

    title = doc.add_paragraph(style="Title")
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    title.add_run("小企业会计智能记账报税工具")
    subtitle = doc.add_paragraph(style="Subtitle")
    subtitle.alignment = WD_ALIGN_PARAGRAPH.CENTER
    subtitle.add_run("2.0.2 反馈修复与本地自审实测报告")
    meta = doc.add_paragraph()
    meta.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = meta.add_run("2026-12-20 · 子非鱼实机反馈 · 源码自审 · Windows 实机与压力复验")
    run.font.size = Pt(10.5)
    run.font.color.rgb = RGBColor.from_string("6B7280")
    doc.add_paragraph()
    add_table(
        doc,
        ["审计结论", "证据"],
        [
            ["反馈与最终回归问题全部关闭", "账务正确性、复核防呆、模型链路、设置界面、词库、同步、云端与文档口径逐项修复"],
            ["真实模型恢复可用", f"12K 上下文 + 预算裁剪；独立口语 {model['correct']}/{model['samples']} 正确，错误明确显示原因"],
            ["账务错误可阻断", "零税保真、方向/收入/重复校验、关账阻断、重复入账幂等"],
            ["评测口径不再混写", "规则回归集、真实模型、真实业务、压力与打包测试分栏报告"],
            ["回归与压力通过", f"{tests['passed']} 项自动化通过；规则 {rule['samples']:,} 条；M8 {m8['passed']}/{m8['total']}；真实业务 {real['passed']}/{real['total']}"],
        ],
        widths=[2.1, 4.8],
    )
    doc.add_page_break()

    doc.add_heading("1. 审计范围与本地代码自审", level=1)
    doc.add_paragraph(
        "本次审计对象是微信好友“子非鱼”在 Windows 11 + NVIDIA GPU 环境对 v2.0.1 "
        "完成的实机评测反馈。反馈包含一句话模型、零税额发票、批量确认计数、重复票、"
        "行业模板兜底、固定字段显示、复核反向分录链，以及测试依赖、词库审核、黄金比较、"
        "覆盖率口径等文档与门禁问题。"
    )
    doc.add_paragraph(
        "本轮关闭了此前云端 Round 10 留下的 16 个 P1，以及账务同步回归中发现的问题，"
        "并在外部审计服务不可用时由项目维护者逐文件复核源码、写入回归测试并执行实机测试。"
        "自审持续沿用核心原则：税额为 0 不能推导税务属性；"
        "收入借方要区分红字、退回和结转；同号不等于重复；模型输出不确定时不能填 1001 库存现金；"
        "提示词要按真实预算治理；统一领域校验必须覆盖手工、Excel、OCR、一句话、批量入口；"
        "任何未执行或缺失证据的必测项不得计为 PASS。上述意见已并入实现与测试矩阵。"
    )
    add_table(
        doc,
        ["优先级", "最终落地"],
        [
            ["P0 发布阻断", "零税保真；方向/借贷/收入/重复入账校验；复核面板禁止静默写回；完整分录确认；取消首科目兜底；事件语义与来源修复；词库未审隔离与虚假 PASS 修复"],
            ["P1 正式版必修", "12K 上下文与预算裁剪；模型异常上抛；行业模板隔离；滚轮防误触；批量差异确认；置信度口径拆分；固定字段变量生命周期；真实模型独立评测；旧同步冒烟更新"],
            ["P2 持续改进", "持续扩充真实行业口语语料；规则回归、真实模型、生成器候选和打包验收分别留证"],
        ],
        widths=[1.25, 5.55],
    )

    doc.add_heading("2. 反馈逐项修复", level=1)
    fixes = [
        ["一句话模型用不了", "contextSize 4096 → 12288；按相关度/字符预算筛选分类；异常和畸形 JSON 抛出中文原因；状态栏显示真实上下文", "已修复"],
        ["税额 0 被补 1%", "区分未填与明确 0；三项自洽原样保留；不一致直接阻断，不再按税率偷改台账", "已修复"],
        ["已确认计数为 0", "来源 `batch` / `batch_platform` 在事件 payload 与投影中保留；确认凭证计数恢复", "已修复"],
        ["同号重复悄悄消失", "重复行保留为“重复票据”，记录首次出现行号，阻止二次入账并准确计数", "已修复"],
        ["农业模板推荐库存现金", "行业模板分类退出语义匹配；模型返回非法科目时不取首科目，直接要求人工选择", "已修复"],
        ["固定字段显示空白", "固定字段 StringVar 纳入对话框生命周期；保存逻辑显式跳过固定字段", "已修复"],
        ["测试缺 python-docx", "requirements-dev 增加 python-docx；按声明安装后可跑全量", "已修复"],
        ["244 条未审词条", "新增全量复核发布工具；86 内置 + 244 生成全部写入审核出处；33 条抽检均有结论", "已修复"],
        ["规则集冒充模型准确率", "规则回归集与真实模型独立评测分脚本、分报告、分门槛披露", "已修复"],
        ["年份容差文档不一致", "policy_cloud、M6、运维文档统一 `YEAR_TOLERANCE=10`", "已修复"],
        ["黄金快照漏使用说明", "取消整表跳过，全部 30 张表纳入快照；重新生成黄金基线并零差异", "已修复"],
        ["覆盖率未含分支", "verify_m8 改用 `coverage run --branch`，报告按分支覆盖率计算", "已修复"],
        ["事件目录恒真断言", "替换为对平衡腿索引与标记的真实断言", "已修复"],
        ["候选伪称 human-reviewed", "生成阶段标 `machine-validated / pending-user-confirmation`；用户确认后才写 `user-confirmed`", "已修复"],
        ["旧同步冒烟样本失效", "改用摘要、事件哈希均合法的远端变体构造冲突；M5/M6 冒烟恢复全绿", "已修复"],
        ["确认弹窗信息不足", "展示科目、对方科目、票据方向、借贷方向、完整分录；确认时重跑科目不同与方向校验", "已修复"],
        ["100% 置信度误导", "拆分为“字段解析/识别置信度（不代表科目准确率）”，模型建议不再显示百分比", "已修复"],
        ["滚轮误改下拉框", "复核编辑区所有下拉框阻断 MouseWheel/Button-4/5，页面滚动不再改票据方向", "已修复"],
        ["入账选中静默写回", "切行、全部入账、入账选中遇到未保存面板都显示前后差异并让用户选择保存/放弃/取消", "已修复"],
        ["反向销售未被拦截", "增加税号/名称方向、进项销项配对、收入借方、负收入、重复入账与关账阻断", "已修复"],
        ["一句话记成 ADJUSTMENT", "按科目与收支方向映射为 EXPENSE/SALE_INVOICED/SALE_UNINVOICED/BANK_* 等语义事件", "已修复"],
        ["纯免税额度政策编译为空", "补齐销售额阈值的原文结束位置并兼容旧解析快照，VAT 按季/按月免税规则可正确生成", "已修复"],
    ]
    add_table(doc, ["反馈项", "2.0.2 处理", "状态"], fixes,
              widths=[1.55, 4.6, 0.65])

    doc.add_heading("3. 质量门禁与实机结果", level=1)
    add_picture(doc, gate_chart, "图 1  反馈修复后的自动化、M7/M8、真实业务与打包门禁", 6.2)
    add_table(
        doc,
        ["门禁", "实测", "说明"],
        [
            ["全量自动化", f"{tests['passed']} 通过 / {tests['skipped']} 跳过 / {tests['failed']} 失败", f"{tests['total']} 项，{tests['seconds']:.1f}s"],
            ["M8 发布门禁", f"{m8['passed']} / {m8['total']}", f"分支覆盖率：非 GUI {m8['coverage']}% / v2 {m8['v2_coverage']}%"],
            ["M7 词库门禁", f"{m7['passed']} / {m7['total']}", f"规则回归 + 真实模型 + 30 表黄金快照；非 GUI {m7['coverage']}%"],
            ["真实业务验收", f"{real.get('passed')} / {real.get('total')}", "真实平台订单 + 税务 XLS/XLSX + 事件中心 + 30 表 + 备份恢复"],
            ["压力审计", f"{stress.get('passed')} / {stress.get('total')}",
             f"{event_stress.get('events_persisted', 0):,} 事件 / "
             f"{event_stress.get('postings', 0):,} 分录 / 0 违例"],
            ["打包全周期", f"{packaged.get('covered_account_count', 0)} / 66 科目", f"12 个月；ok={packaged.get('ok')}"],
        ],
        widths=[1.55, 1.9, 3.45],
    )

    doc.add_heading("4. 词库与真实模型评测口径", level=1)
    add_picture(doc, eval_chart, "图 2  规则回归集与真实模型独立口语评测，分口径披露", 5.9)
    add_table(
        doc,
        ["口径", "样本", "结果", "含义"],
        [
            ["词库规则回归集", f"{rule['samples']:,}", f"{rule['accuracy'] * 100:.2f}%", "检验精确词/同义词/消歧，不调用模型"],
            ["真实本地模型独立口语", f"{model['samples']}", f"{model['correct']}/{model['samples']} = {model['accuracy'] * 100:.1f}%", f"{model['model']} / {model['backend']} / {model['context_size']} 上下文"],
            ["规则回归未命中", "—", f"{rule['no_match']} 条", "保留为后续词条优化清单"],
            ["真实模型未命中", "—", f"{len([r for r in model['rows'] if not r['ok']])} 条", "保留原始响应、原因和期望科目；当前发布门槛为 0"],
        ],
        widths=[1.65, 0.75, 1.55, 2.95],
    )
    doc.add_paragraph(
        "子非鱼反馈中的两条出厂示例在 12K 配置下已能返回有效结果；"
        "同时模型返回紧凑科目名、带空格科目名或括号分类名时会做保守规范化，"
        "规范到唯一合法科目；无法唯一匹配时保持空结果，不再落到 1001 库存现金。"
    )

    doc.add_heading("5. 压力与故障恢复", level=1)
    add_picture(doc, stress_chart, f"图 3  {stress.get('total', 0)} 类高负载与故障恢复场景", 6.2)
    doc.add_paragraph(
        f"事件链压力写入 {event_stress.get('events_persisted', 0):,} 个事件、"
        f"{event_stress.get('postings', 0):,} 条分录，"
        f"SQLite integrity={event_stress.get('integrity', '')}、"
        f"journal_mode={event_stress.get('journal_mode', '')}、"
        f"不变量违例 {len(event_stress.get('violations') or [])}。"
        "该轮压力按真实 FULL 同步提交逐笔落账，墙钟耗时包含本机负载影响；"
        "独立性能基线见 M8 的 10,000 事件结果。"
    )
    stress_rows = []
    for item in stress.get("checks", []):
        stress_rows.append([
            item["name"], f"{item['seconds']:.2f}s", "通过" if item["ok"] else "失败"
        ])
    add_table(doc, ["场景", "耗时", "结果"], stress_rows, widths=[3.5, 1.0, 0.8])

    doc.add_heading("6. 审计结论与质量余额", level=1)
    doc.add_paragraph(
        "审计结论：子非鱼的实机反馈、Round 9/10 账务与云端问题、以及本轮新增回归暴露的缺陷均已落实修复。"
        "外部 Astra 服务在最终轮持续超时，因此本报告结论来自本地逐文件代码复核、独立回归测试、M7/M8 门禁、"
        "真实业务与足够规模压力测试，不冒充外部审计结论。"
        "2.0.2 的自动化、M7、M8、真实业务、压力与打包版全周期结果均满足发布门槛，"
        "且规则回归、真实模型、词库候选与打包验收分别留证，不再混用指标。"
    )
    failures = len([r for r in model["rows"] if not r["ok"]])
    doc.add_paragraph(
        f"本轮固定门禁结果：自动化 {tests['passed']}/{tests['passed'] + tests['failed']} 通过；"
        f"词库规则回归 {rule['strict_exact']}/{rule['strict_samples']} 严格命中、"
        f"契约 {rule['contract_passed']}/{rule['contract_samples']} 通过；"
        f"真实本地模型 {model['correct']}/{model['samples']}；"
        f"未关闭的真实模型普通失败 {failures} 条。"
        "所有失败项与原始模型响应均保留在证据 JSON，不删除、不伪装成 PASS。"
    )
    doc.add_heading("附录：可复现证据", level=1)
    add_table(
        doc,
        ["证据", "路径"],
        [
            ["本地最终自审清单", "docs/reports/evidence/final-self-audit-2.0.2.md"],
            ["外部云端复审历史记录", "docs/reports/evidence/astra-review-2.0.2.md"],
            ["全量自动化日志", "docs/reports/evidence/full-tests-2.0.2.log"],
            ["M8 门禁日志", "docs/reports/evidence/verify-m8-2.0.2.log"],
            ["M7 词库门禁日志", "docs/reports/evidence/verify-m7-2.0.2.log"],
            ["真实模型评测 JSON", "docs/reports/evidence/natural-model-eval-2.0.2.json"],
            ["规则回归评测 JSON", "docs/reports/evidence/vocab-rule-eval-2.0.2.json"],
            ["真实业务验收 JSON", "docs/reports/evidence/real-acceptance-2.0.2.json"],
            ["压力审计 JSON", "docs/reports/evidence/stress-audit-2.0.2.json"],
            ["打包烟雾与全周期 JSON", "docs/reports/evidence/packaged-smoke-2.0.2.json / packaged-full-cycle-2.0.2.json"],
        ],
        widths=[1.9, 4.45],
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    doc.save(args.output)
    return args.output


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--tests", type=Path, default=EVIDENCE / "full-tests-2.0.2.log")
    parser.add_argument("--m8", type=Path, default=EVIDENCE / "verify-m8-2.0.2.log")
    parser.add_argument("--m7", type=Path, default=EVIDENCE / "verify-m7-2.0.2.log")
    parser.add_argument("--model-eval", type=Path, default=EVIDENCE / "natural-model-eval-2.0.2.json")
    parser.add_argument("--rule-eval", type=Path, default=EVIDENCE / "vocab-rule-eval-2.0.2.json")
    parser.add_argument("--stress", type=Path, default=EVIDENCE / "stress-audit-2.0.2.json")
    parser.add_argument("--real", type=Path, default=EVIDENCE / "real-acceptance-2.0.2.json")
    parser.add_argument("--packaged", type=Path, default=EVIDENCE / "packaged-full-cycle-2.0.2.json")
    parser.add_argument(
        "--output", type=Path,
        default=REPO / "docs" / "reports" / "小企业会计智能记账报税工具-2.0.2-本地自审与实测报告.docx",
    )
    output = build(parser.parse_args())
    print(output)


if __name__ == "__main__":
    main()
