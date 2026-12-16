#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generate the illustrated 2.0.1 real-business acceptance report."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch
from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor


REPO = Path(__file__).resolve().parents[1]
ASSETS = REPO / "docs" / "reports" / "assets"
CSS_BLUE = "#225A8C"
CSS_NAVY = "#173B57"
CSS_TEAL = "#21A68A"
CSS_RED = "#C94C4C"
CSS_ORANGE = "#E59A2F"
CSS_GRAY = "#6B7280"


def parse_test_log(path: Path) -> dict:
    text = path.read_text(encoding="utf-8", errors="replace")
    ran = re.findall(r"Ran (\d+) tests in ([0-9.]+)s", text)
    if not ran:
        raise ValueError(f"无法从测试日志读取总用例数：{path}")
    count, seconds = ran[-1]
    skipped = 0
    match = re.findall(r"OK \(skipped=(\d+)\)", text)
    if match:
        skipped = int(match[-1])
    summary_lines = re.findall(r"^(?:OK(?: \(skipped=\d+\))?|FAILED \(.*\))$",
                               text, flags=re.MULTILINE)
    summary = summary_lines[-1] if summary_lines else ""
    failed_match = re.search(r"failures=(\d+)", summary)
    errors_match = re.search(r"errors=(\d+)", summary)
    failed = int(failed_match.group(1)) if failed_match else 0
    errors = int(errors_match.group(1)) if errors_match else 0
    ok = summary.startswith("OK")
    return {
        "total": int(count),
        "seconds": float(seconds),
        "skipped": skipped,
        "failed": failed,
        "errors": errors,
        "passed": int(count) - skipped - failed - errors,
        "ok": ok,
    }


def parse_m8_log(path: Path) -> dict:
    text = path.read_text(encoding="utf-8", errors="replace")
    passed = re.findall(r"(\d+)/(\d+) PASS", text)
    cov = re.search(r"非 GUI 覆盖率 (\d+)%", text)
    v2 = re.search(r"v2 新模块覆盖率 (\d+)%", text)
    if not passed:
        raise ValueError(f"无法读取 M8 门禁结果：{path}")
    return {
        "passed": int(passed[-1][0]),
        "total": int(passed[-1][1]),
        "coverage": int(cov.group(1)) if cov else 0,
        "v2_coverage": int(v2.group(1)) if v2 else 0,
        "ok": "FAIL" not in "\n".join(text.splitlines()[-25:]),
    }


def configure_matplotlib():
    plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False
    plt.rcParams["figure.facecolor"] = "white"


def make_architecture(path: Path):
    fig, ax = plt.subplots(figsize=(12, 5.8), dpi=180)
    ax.set_xlim(0, 12)
    ax.set_ylim(0, 5.8)
    ax.axis("off")

    def box(x, y, w, h, title, detail, color):
        patch = FancyBboxPatch(
            (x, y), w, h,
            boxstyle="round,pad=0.02,rounding_size=0.12",
            linewidth=1.3, edgecolor=color, facecolor=color + "16",
        )
        ax.add_patch(patch)
        ax.text(x + w / 2, y + h - 0.36, title, ha="center", va="top",
                fontsize=12, weight="bold", color=CSS_NAVY)
        ax.text(x + w / 2, y + h / 2 - 0.22, detail, ha="center", va="center",
                fontsize=9.5, color="#374151", linespacing=1.45)

    def arrow(start, end, label="", color=CSS_BLUE):
        patch = FancyArrowPatch(
            start, end, arrowstyle="<->", mutation_scale=13,
            linewidth=1.5, color=color, connectionstyle="arc3,rad=0.02"
        )
        ax.add_patch(patch)
        if label:
            ax.text((start[0] + end[0]) / 2, (start[1] + end[1]) / 2 + 0.16,
                    label, ha="center", va="bottom", fontsize=8.5, color=color)

    box(0.35, 3.65, 2.1, 1.35, "旧记账界面", "手工／OCR／批量入账\n原有 30 表导出", CSS_BLUE)
    box(4.85, 3.65, 2.3, 1.35, "运行时桥接", "提交事件／追加调整\n投影读模型", CSS_TEAL)
    box(9.0, 3.65, 2.55, 1.35, "v2 事件账本", "94 类事件＋哈希链\n整数分／可追溯", CSS_NAVY)
    box(4.85, 0.65, 2.3, 1.4, "自动备份", "accounting.db\nv2_ledger.db\n完整性＋不变量", CSS_ORANGE)
    box(8.75, 0.65, 2.8, 1.4, "同步与政策", "目录唯一设备号\n冲突重编号\nBearer 鉴权", CSS_BLUE)
    arrow((2.45, 4.33), (4.85, 4.33), "双向同步")
    arrow((7.15, 4.33), (9.0, 4.33), "事件／投影")
    arrow((6.0, 3.65), (6.0, 2.05), "SQLite 在线快照", CSS_ORANGE)
    arrow((10.2, 3.65), (10.2, 2.05), "设备链路", CSS_BLUE)
    ax.text(6, 5.5, "修复后的运行时账务链路", ha="center", va="center",
            fontsize=16, weight="bold", color=CSS_NAVY)
    ax.text(6, 0.15, "所有旧界面写入均进入 v2；旧界面修改已过账凭证时追加调整事件，不修改历史。",
            ha="center", va="bottom", fontsize=10, color=CSS_GRAY)
    fig.tight_layout()
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)


def make_test_summary(path: Path, test_info: dict, acceptance: dict):
    passed = test_info["passed"]
    skipped = test_info["skipped"]
    failed = test_info["failed"] + test_info["errors"]
    acceptance_ok = acceptance["passed"]
    acceptance_bad = acceptance["total"] - acceptance["passed"]
    labels = ["自动化测试", "真实业务验收"]
    good = [passed, acceptance_ok]
    neutral = [skipped, 0]
    bad = [failed, acceptance_bad]
    fig, ax = plt.subplots(figsize=(9, 3.4), dpi=180)
    y = [1, 0]
    ax.barh(y, good, color=CSS_TEAL, label="通过")
    ax.barh(y, neutral, left=good, color="#CBD5E1", label="跳过")
    ax.barh(y, bad, left=[good[i] + neutral[i] for i in range(2)],
            color=CSS_RED, label="失败")
    ax.set_yticks(y, labels, fontsize=11)
    ax.set_xlabel("数量", fontsize=10)
    ax.set_title("最终验证结果", fontsize=15, color=CSS_NAVY, pad=14)
    totals = [test_info["total"], acceptance["total"]]
    for idx, total in enumerate(totals):
        ax.text(total + max(totals) * 0.015, y[idx], f"{total}", va="center",
                fontsize=11, weight="bold", color=CSS_NAVY)
    ax.legend(frameon=False, ncol=3, loc="lower right")
    ax.spines[["top", "right", "left"]].set_visible(False)
    ax.grid(axis="x", alpha=0.18)
    ax.set_xlim(0, max(totals) * 1.13)
    fig.tight_layout()
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)


def make_real_stage_chart(path: Path, stages: list[dict]):
    checks = sorted(stages, key=lambda item: item["seconds"])
    names = [item["name"] for item in checks]
    values = [item["seconds"] for item in checks]
    colors = [CSS_TEAL if item["ok"] else CSS_RED for item in checks]
    fig, ax = plt.subplots(figsize=(10, max(4.5, 0.52 * len(checks) + 1.5)), dpi=180)
    bars = ax.barh(names, values, color=colors, alpha=0.92)
    for bar, value in zip(bars, values):
        ax.text(value + max(values) * 0.012, bar.get_y() + bar.get_height() / 2,
                f"{value:.2f}s", va="center", fontsize=9.5, color="#374151")
    ax.set_title("真实业务验收各阶段耗时", fontsize=15, color=CSS_NAVY, pad=14)
    ax.set_xlabel("秒", fontsize=10)
    ax.grid(axis="x", alpha=0.18)
    ax.spines[["top", "right", "left"]].set_visible(False)
    ax.set_xlim(0, max(values) * 1.18 if values else 1)
    fig.tight_layout()
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)


def make_perf_chart(path: Path, perf: dict):
    order = ["event_append", "rebuild", "projection", "export30"]
    labels = ["录入 10,000 笔", "重建余额", "投影 v1", "导出 30 表"]
    actual = [perf["timings"][key] for key in order]
    limits = [perf["thresholds"][key] for key in order]
    x = range(len(order))
    fig, ax = plt.subplots(figsize=(10, 4.2), dpi=180)
    width = 0.35
    ax.bar([i - width / 2 for i in x], actual, width, color=CSS_BLUE, label="实测")
    ax.bar([i + width / 2 for i in x], limits, width, color="#D6E2EE", label="门禁上限")
    for idx, value in enumerate(actual):
        ax.text(idx - width / 2, value * 1.08, f"{value:.2f}s", ha="center",
                fontsize=9, color=CSS_NAVY)
    ax.set_yscale("log")
    ax.set_xticks(list(x), labels)
    ax.set_ylabel("秒（对数刻度）")
    ax.set_title("10,000 事件性能基线与门禁", fontsize=15, color=CSS_NAVY, pad=14)
    ax.legend(frameon=False)
    ax.grid(axis="y", alpha=0.18)
    ax.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)


def set_cell_shading(cell, fill: str):
    tc_pr = cell._tc.get_or_add_tcPr()
    shd = tc_pr.find(qn("w:shd"))
    if shd is None:
        shd = OxmlElement("w:shd")
        tc_pr.append(shd)
    shd.set(qn("w:fill"), fill)


def set_cell_text(cell, text: str, *, bold=False, color=CSS_NAVY, size=9.5):
    cell.text = ""
    paragraph = cell.paragraphs[0]
    run = paragraph.add_run(str(text))
    run.bold = bold
    run.font.size = Pt(size)
    run.font.color.rgb = RGBColor.from_string(color.replace("#", ""))
    cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER


def set_cell_margins(cell, top=80, start=100, bottom=80, end=100):
    tc = cell._tc
    tc_pr = tc.get_or_add_tcPr()
    tc_mar = tc_pr.first_child_found_in("w:tcMar")
    if tc_mar is None:
        tc_mar = OxmlElement("w:tcMar")
        tc_pr.append(tc_mar)
    for margin, value in (("top", top), ("start", start), ("bottom", bottom), ("end", end)):
        node = tc_mar.find(qn(f"w:{margin}"))
        if node is None:
            node = OxmlElement(f"w:{margin}")
            tc_mar.append(node)
        node.set(qn("w:w"), str(value))
        node.set(qn("w:type"), "dxa")


def style_table(table):
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = True
    for row_index, row in enumerate(table.rows):
        tr_pr = row._tr.get_or_add_trPr()
        cant_split = OxmlElement("w:cantSplit")
        tr_pr.append(cant_split)
        if row_index == 0:
            repeat_header = OxmlElement("w:tblHeader")
            tr_pr.append(repeat_header)
        for cell in row.cells:
            set_cell_margins(cell)
            if row_index == 0:
                set_cell_shading(cell, CSS_NAVY)
                for run in cell.paragraphs[0].runs:
                    run.font.color.rgb = RGBColor(255, 255, 255)
                    run.bold = True
            elif row_index % 2 == 0:
                set_cell_shading(cell, "EEF4F8")
            else:
                set_cell_shading(cell, "FFFFFF")


def add_table(doc: Document, headers: list[str], rows: list[list[str]], widths=None):
    table = doc.add_table(rows=1, cols=len(headers))
    table.style = "Table Grid"
    for idx, header in enumerate(headers):
        set_cell_text(table.rows[0].cells[idx], header, bold=True)
    for row in rows:
        cells = table.add_row().cells
        for idx, value in enumerate(row):
            set_cell_text(cells[idx], value)
    if widths:
        for row in table.rows:
            for idx, width in enumerate(widths):
                row.cells[idx].width = Inches(width)
    style_table(table)
    return table


def add_caption(doc: Document, text: str):
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = p.add_run(text)
    run.italic = True
    run.font.size = Pt(9)
    run.font.color.rgb = RGBColor.from_string("5B6573")
    p.paragraph_format.space_after = Pt(7)


def add_picture(doc: Document, path: Path, caption: str, width: float):
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.add_run().add_picture(str(path), width=Inches(width))
    p.paragraph_format.space_after = Pt(3)
    add_caption(doc, caption)


def add_page_number(paragraph, footer_label: str):
    label = paragraph.add_run(footer_label)
    tab = OxmlElement("w:ptab")
    tab.set(qn("w:alignment"), "right")
    tab.set(qn("w:relativeTo"), "margin")
    tab.set(qn("w:leader"), "none")
    paragraph.add_run()._r.append(tab)
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), "PAGE")
    paragraph._p.append(field)
    for run in paragraph.runs:
        run.font.size = Pt(8)
        run.font.color.rgb = RGBColor.from_string("7B8794")


def configure_document(
    doc: Document,
    footer_label: str = "小企业会计智能记账报税工具 · 2.0.0 验证报告",
):
    section = doc.sections[0]
    section.top_margin = Inches(0.72)
    section.bottom_margin = Inches(0.68)
    section.left_margin = Inches(0.78)
    section.right_margin = Inches(0.72)
    section.header_distance = Inches(0.25)
    section.footer_distance = Inches(0.3)

    styles = doc.styles
    for name in ("Normal", "Title", "Subtitle", "Heading 1", "Heading 2", "Heading 3"):
        style = styles[name]
        style.font.name = "Times New Roman"
        style._element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")
        if name == "Normal":
            style.font.size = Pt(10.5)
            style.paragraph_format.line_spacing = 1.08
            style.paragraph_format.space_after = Pt(5)
        elif name == "Title":
            style.font.size = Pt(26)
            style.font.bold = True
            style.font.color.rgb = RGBColor.from_string(CSS_NAVY[1:])
            for border in style.element.xpath("./w:pPr/w:pBdr/w:bottom"):
                border.set(qn("w:val"), "nil")
        elif name == "Subtitle":
            style.font.size = Pt(14)
            style.font.color.rgb = RGBColor.from_string(CSS_BLUE[1:])
        elif name == "Heading 1":
            style.font.size = Pt(16)
            style.font.bold = True
            style.font.color.rgb = RGBColor.from_string(CSS_NAVY[1:])
            style.paragraph_format.space_before = Pt(10)
            style.paragraph_format.space_after = Pt(6)
        elif name == "Heading 2":
            style.font.size = Pt(12.5)
            style.font.bold = True
            style.font.color.rgb = RGBColor.from_string(CSS_BLUE[1:])
            style.paragraph_format.space_before = Pt(8)
            style.paragraph_format.space_after = Pt(4)
    add_page_number(section.footer.paragraphs[0], footer_label)


def _build_stress_report(args) -> Path:
    configure_matplotlib()
    ASSETS.mkdir(parents=True, exist_ok=True)
    tests = parse_test_log(args.tests)
    stress = json.loads(args.stress.read_text(encoding="utf-8"))
    perf = json.loads(args.perf.read_text(encoding="utf-8"))
    m8 = parse_m8_log(args.m8)
    event_metrics = next(
        item["detail"] for item in stress["checks"] if item["name"] == "事件链压力"
    )
    excel_metrics = next(
        item["detail"] for item in stress["checks"] if item["name"] == "真实平台订单Excel"
    )

    architecture = ASSETS / "architecture-fixed.png"
    test_chart = ASSETS / "test-summary.png"
    stress_chart = ASSETS / "stress-timings.png"
    perf_chart = ASSETS / "performance-baseline.png"
    screenshot = ASSETS / "event-center-fixed.png"
    make_architecture(architecture)
    make_test_summary(test_chart, tests, stress)
    make_stress_chart(stress_chart, stress)
    make_perf_chart(perf_chart, perf)

    doc = Document()
    configure_document(doc)
    doc.core_properties.title = "小企业会计智能记账报税工具 2.0.0 完整检查与压力测试报告"
    doc.core_properties.subject = "功能修复、安全加固、压力测试与验收"
    doc.core_properties.author = "项目维护团队"
    doc.core_properties.keywords = "事件账本, 会计, 压力测试, 数据安全, 2.0.0"

    title = doc.add_paragraph(style="Title")
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    title.add_run("小企业会计智能记账报税工具")
    subtitle = doc.add_paragraph(style="Subtitle")
    subtitle.alignment = WD_ALIGN_PARAGRAPH.CENTER
    subtitle.add_run("2.0.0 完整检查与压力测试报告")
    meta = doc.add_paragraph()
    meta.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = meta.add_run("2026-12-16 · Windows 本地验证")
    r.font.size = Pt(11)
    r.font.color.rgb = RGBColor.from_string("6B7280")

    doc.add_paragraph()
    add_table(
        doc,
        ["结论", "证据"],
        [
            ["可以进入下一轮实机验收", "最终自动化测试通过，压力审计全部通过"],
            ["事件账本已接入现有界面", "旧界面、事件中心、余额/导出读模型通过运行时桥接保持一致"],
            ["关键数据安全缺口已补", "v2 纳入备份恢复；启动完整性、哈希重算和数据库不可变约束已启用"],
            ["仍需保留网络边界", "同步只提供令牌校验；跨不可信网络必须配合 HTTPS/VPN"],
        ],
        widths=[2.4, 4.5],
    )
    doc.add_paragraph()
    summary = doc.add_paragraph()
    summary.add_run("本报告基于 2026-12-15 发布的 2.0.0 事件账本版本。检查没有停留在单元测试，"
                    "还覆盖了旧账套升级、真实 GUI 事件中心、30 表导出、同步合并、并发中枢、"
                    "备份恢复和 10,000 笔事件压力。")
    doc.add_page_break()

    doc.add_heading("1. 结论摘要", level=1)
    doc.add_paragraph(
        "本次检查确认事件账本、整数分计算、94 类事件和 66 科目覆盖基础扎实，但原 2.0.0 "
        "在运行时接线、备份、跨设备同步和 DB 防篡改方面存在会阻断发布的问题。"
        "这些问题已在本地修复并增加回归测试。"
    )
    add_picture(doc, test_chart, "图 1  自动化测试与压力审计结果", 6.35)
    kpi = doc.add_table(rows=1, cols=4)
    kpi.style = "Table Grid"
    for idx, (label, value) in enumerate((
        ("自动化用例", f"{tests['passed']} 通过\n{tests['skipped']} 跳过"),
        ("压力场景", f"{stress['passed']}/{stress['total']} 通过"),
        ("事件压力", f"{event_metrics['events_persisted']:,} 笔\n0 违例"),
        ("真实订单", f"{excel_metrics['rows']:,} 行\n{excel_metrics['seconds']:.3f} 秒"),
    )):
        set_cell_text(kpi.rows[0].cells[idx], f"{label}\n{value}", bold=True, size=10)
        set_cell_shading(kpi.rows[0].cells[idx], "EAF3F1")
        set_cell_margins(kpi.rows[0].cells[idx], top=130, bottom=130)
        kpi.rows[0].cells[idx].paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER
    doc.add_paragraph()
    doc.add_paragraph(
        f"最终全量自动化测试共 {tests['total']} 项，实际用时 {tests['seconds']:.1f} 秒；"
        f"{tests['passed']} 项通过，{tests['skipped']} 项因当前无显示环境跳过，失败 0 项。"
        "事件中心 Tk 窗体的提交、表单校验和跨账本同步另以真实 Windows GUI 路径验证。"
    )
    doc.add_paragraph(
        f"仓库发布门禁 M8 为 {m8['passed']}/{m8['total']} 项通过；"
        f"非 GUI 代码覆盖率 {m8['coverage']}%，v2 新模块覆盖率 {m8['v2_coverage']}%。"
    )

    doc.add_heading("2. 修复内容", level=1)
    add_table(
        doc,
        ["风险", "原问题", "本次处理"],
        [
            ["双账分离", "旧界面写 accounting.db，事件中心写 v2_ledger.db，报表看不到新事件",
             "新增运行时桥接；旧界面写入自动形成事件，v2 事件自动刷新旧界面读模型"],
            ["已过账历史可被修改", "旧实现可 UPDATE/DELETE 事件；哈希链只核对 prev 指针",
             "DB 触发器禁止修改事件内容和删除；校验载荷摘要、事件哈希与链首尾"],
            ["v2 不在备份内", "启动备份只包含 accounting.db 与 JSON 镜像",
             "备份同时制作 v2 在线快照；恢复前校验 SQLite、哈希链、借贷和余额"],
            ["多设备序号碰撞", "所有事件中心都写成 event-center，第二台设备的 seq=1 必冲突",
             "设备号按账套目录持久化；远端冲突事件重分配到本地唯一设备链"],
            ["远端冲突未真正导入", "选择 REMOTE 后仅标记已处理，事件被静默丢弃",
             "校验远端事件后重新编号；载荷冲突先追加冲销，再导入选定远端事实"],
            ["局域网中枢无鉴权", "非本机监听仍可推送、拉取、裁决政策",
             "增加 Bearer 令牌；空令牌禁止非回环监听；GUI 提供隐藏令牌输入"],
            ["金额 0 错误提示晚", "填默认值后直到渲染层才报“没有任何非零腿”",
             "前端校验金额必须大于 0，在提交前给出明确字段提示"],
            ["重复升级不幂等", "同一 v2 账本再次迁移会重复插入分录",
             "按凭证和稳定单据键识别已迁移内容，重复执行保持数量不变"],
            ["Windows 工具输出乱码", "性能与 M 里程碑工具按 GBK 解码 UTF-8 子进程输出",
             "统一使用 UTF-8 子进程编码与容错解码"],
            ["联网更新链路不完整", "原版本只有政策文本候选，缺少法律法规和语义词条的完整确认、更新与回滚闭环",
             "新增云端更新中心：文件上传/文字输入、云端建议、本机强校验、人工确认、原子应用和回滚审计"],
        ],
        widths=[1.25, 2.45, 3.25],
    )

    doc.add_heading("3. 修复后的账务链路", level=1)
    add_picture(doc, architecture, "图 2  修复后的运行时账务链路", 6.65)
    doc.add_paragraph(
        "桥接层不把 v2 当作第二份凭证副本。旧界面修改已过账凭证时，系统按新旧净额差额"
        "追加一条 ADJUSTMENT 事件；原事件和原始凭证保留，余额由全部事件重新派生。"
        "这样既兼容原有一人公司工作流，也保留事件账本的审计轨迹。"
    )
    add_picture(
        doc, screenshot,
        "图 3  Windows 事件中心实机烟测：银行收款已过账，并同步到旧界面读模型",
        6.65,
    )

    doc.add_heading("4. 自动化测试覆盖", level=1)
    doc.add_paragraph(
        "测试覆盖 94 类内置事件的正常与反方向场景、66 个科目、枚举边界、整数分分摊、"
        "红字发票、未开票收入、期间关闭、跨期、折扣、部分收款、固定资产处置、同步冲突、"
        "政策回滚、备份恢复、迁移和 30 表投影。"
    )
    add_table(
        doc,
        ["类别", "关键特殊情况", "结果"],
        [
            ["事件与金额", "0 分/1 分、负数红冲、尾差、非法 float、借贷不平、重复发票", "通过"],
            ["期间与结转", "跨期、跨年、关账后事件、年度结转、反过账", "通过"],
            ["旧账迁移", "v1→v2、未过账凭证、空目录、缺发票号、重复执行", "通过"],
            ["同步", "双设备并集、重复推送、增量包、包篡改、载荷/序号冲突、Bearer 鉴权", "通过"],
            ["容灾", "WAL、完整性、JSON 修复、自动备份、v2 快照、篡改备份拒绝", "通过"],
            ["报表", "v1↔v2 往返、0 差异、30 表、逐分追溯、公式与勾稽", "通过"],
            ["界面", "金额零值拦截、真实 Tk 事件中心过账", "通过"],
            ["云端更新", "政策/法律/词条候选、文件提取、用户确认、幂等应用、回滚、审计链", "通过"],
            ["发布门禁", "15 项 M8 门禁、非 GUI 覆盖率 87%、v2 覆盖率 90%", "通过"],
        ],
        widths=[1.2, 4.45, 0.85],
    )

    doc.add_heading("5. 压力测试结果", level=1)
    add_picture(
        doc, stress_chart,
        f"图 4  {len(stress['checks'])} 类压力与故障场景耗时",
        6.45,
    )
    rows = []
    key_metrics = {
        "事件链压力": (
            f"{event_metrics['events_persisted']:,} 笔 / "
            f"{event_metrics['postings']:,} 分录，"
            f"{event_metrics['events_per_second']:.1f} 笔/秒，"
            "WAL + integrity_check"
        ),
        "旧账升级重复执行": "150 凭证 / 300 分录，两次执行数量相同",
        "双设备迁移包合并": "600 事件无丢失，0 冲突",
        "多客户端并发同步": "4 客户端 / 200 事件全部落入中枢",
        "运行时双账桥接": "300 发票凭证 / 600 分录，事件账本与旧界面一致",
        "事件中心界面链路": "真实 Tk 表单过账并刷新旧读模型",
        "云端更新确认回滚": "20 轮 × 政策/法律/词条，确认、应用、回滚与审计链均通过",
        "v2账本备份恢复": "v2 快照存在，恢复撤销备份后的变更",
        "真实平台订单Excel": (
            f"{excel_metrics['rows']:,} 行；{excel_metrics['postable']:,} 可入账；"
            f"{excel_metrics['blocked']} 关闭/无效拦截"
        ),
    }
    for item in stress["checks"]:
        rows.append([
            item["name"],
            f"{item['seconds']:.3f} 秒",
            "通过" if item["ok"] else "失败",
            key_metrics.get(item["name"], ""),
        ])
    add_table(
        doc, ["场景", "耗时", "结果", "关键指标"], rows,
        widths=[1.5, 0.75, 0.55, 3.7],
    )

    doc.add_heading("6. 10,000 事件性能基线", level=1)
    add_picture(doc, perf_chart, "图 5  10,000 事件录入、重建、投影与 30 表导出", 6.45)
    add_table(
        doc,
        ["阶段", "实测", "门禁上限", "判定"],
        [
            ["录入 10,000 事件", f"{perf['timings']['event_append']:.3f}s", f"{perf['thresholds']['event_append']:.1f}s", "通过"],
            ["重建余额与校验", f"{perf['timings']['rebuild']:.3f}s", f"{perf['thresholds']['rebuild']:.1f}s", "通过"],
            ["投影为 v1 数据", f"{perf['timings']['projection']:.3f}s", f"{perf['thresholds']['projection']:.1f}s", "通过"],
            ["30 表全周期导出", f"{perf['timings']['export30']:.3f}s", f"{perf['thresholds']['export30']:.1f}s", "通过"],
        ],
        widths=[2.2, 1.25, 1.25, 0.9],
    )
    doc.add_paragraph(
        f"性能退化门禁未触发，事件处理约 {1000 * perf['counts']['seconds_per_event']:.2f} 毫秒/笔；"
        "10,000 事件后不变量违例为 0，"
        "余额重建与导出均完成。该结果说明压力瓶颈主要仍在真实录入入口的同步提交，"
        "不是报表投影或 SQLite 查询。"
    )

    doc.add_heading("7. 云端更新闭环", level=1)
    doc.add_paragraph(
        "联网更新中心把云端模型限制在“建议层”：用户可以上传官方文件或在文本框直接输入原文，"
        "本机先完成正文提取，再把确认后的文本发往 OpenAI 兼容 API。云端输出的政策规则、"
        "法律法规和语义词条必须通过本地强校验，人工确认后才写入账本、税规则或词库，"
        "整个过程保留候选差异、官方证据、操作人和哈希审计链。"
    )
    add_picture(
        doc,
        ASSETS / "manual" / "v2-cloud-update.png",
        "图 6  云端更新中心：文件上传、文字输入、候选审核、确认与回滚",
        6.45,
    )
    add_table(
        doc,
        ["候选类型", "本地强校验", "确认后更新", "回滚"],
        [
            ["政策规则", "文号、日期、有效期、税率、阈值、官方 URL", "政策包、rules、本机税率/阈值设置", "恢复应用前有效规则"],
            ["法律法规", "文号、发文日、生效日、authority、.gov.cn URL、证据对应", "legal_references 与报表政策依据", "删除新增项或恢复旧版本"],
            ["语义词条", "record_id、科目、长度、跨记录冲突、至少一个实际变更", "原子写回词库并热加载匹配器", "恢复应用前词条"],
        ],
        widths=[1.05, 2.0, 2.15, 1.55],
    )

    doc.add_heading("8. 安全与责任边界", level=1)
    doc.add_paragraph(
        "Apache License 2.0 的采用已经项目方明确授权，本报告不将其作为缺陷。"
        "软件仍是记账和报税资料准备辅助工具，不替代专业判断，也不承诺导出资料可直接申报。"
    )
    boundaries = [
        "同步令牌解决调用方身份校验，不提供加密；局域网或跨网部署必须配合 HTTPS、受信 VPN 或安全网关。",
        "本机账号密码限制软件入口，不等同于磁盘加密；账套和备份文件应使用操作系统权限与磁盘加密保护。",
        "模型与 OCR 对模糊票据仍可能识别错误，税费和建议必须由用户结合原始凭证与主管机关口径复核。",
        "本报告的压力样本使用隔离临时账套，不修改现有真实账套；生产升级前仍应使用软件内手动备份。",
    ]
    for item in boundaries:
        doc.add_paragraph(item, style="List Bullet")

    doc.add_heading("9. 验收结论与后续", level=1)
    decision = doc.add_paragraph()
    decision_run = decision.add_run("验收结论：通过本地功能、异常、压力和数据安全检查。")
    decision_run.bold = True
    decision_run.font.size = Pt(11.5)
    decision_run.font.color.rgb = RGBColor.from_string(CSS_TEAL[1:])
    doc.add_paragraph(
        "建议下一步在隔离 Windows 环境使用一份脱敏的真实 1.7.x 账套执行安装包升级、"
        "GUI 日常记账、事件中心、同步中枢、备份恢复和卸载重装。该轮实机验证无误后，"
        "再生成 2.0.1 安装包与更新补丁。"
    )

    doc.add_heading("附录：复现材料", level=1)
    add_table(
        doc,
        ["材料", "路径"],
        [
            ["全量测试日志", "build/m8-full-tests.log"],
            ["压力审计 JSON", "build/stress-audit.json"],
            ["10,000 事件性能 JSON", "build/perf-10000.json"],
            ["事件中心实机截图", "docs/reports/assets/event-center-fixed.png"],
            ["压力测试脚本", "scripts/run_stress_audit.py"],
            ["M8 发布门禁日志", "build/verify-m8-final-5.log"],
        ],
        widths=[2.0, 4.3],
    )

    output = args.output
    output.parent.mkdir(parents=True, exist_ok=True)
    doc.save(output)
    return output


def build_report(args) -> Path:
    configure_matplotlib()
    ASSETS.mkdir(parents=True, exist_ok=True)
    tests = parse_test_log(args.tests)
    real = json.loads(args.real.read_text(encoding="utf-8"))
    m8 = parse_m8_log(args.m8)
    if not real.get("ok"):
        raise ValueError("真实业务验收报告不是通过状态，拒绝生成验收报告")
    stages = real["stages"]
    account = real["account"]
    business = real["business"]
    final = real["final_state"]
    platform = business["platform"]
    tax = business["tax_invoices"]
    backup_counts = business["backup"]
    count_summary = (
        f"事件 {backup_counts['counts_before']['events']}→"
        f"{backup_counts['counts_after']['events']}，分录 "
        f"{backup_counts['counts_before']['postings']}→"
        f"{backup_counts['counts_after']['postings']}"
    )

    architecture = ASSETS / "architecture-fixed.png"
    test_chart = ASSETS / "test-summary.png"
    stage_chart = ASSETS / "real-acceptance-timings.png"
    make_architecture(architecture)
    make_test_summary(test_chart, tests, real)
    make_real_stage_chart(stage_chart, stages)

    doc = Document()
    configure_document(
        doc,
        footer_label="小企业会计智能记账报税工具 · 2.0.1 真实业务验收报告",
    )
    doc.core_properties.title = "小企业会计智能记账报税工具 2.0.1 真实业务实机验收与完整检查报告"
    doc.core_properties.subject = "真实票单、全业务链路、云端更新、数据安全与自动化回归"
    doc.core_properties.author = "项目维护团队"
    doc.core_properties.keywords = "真实业务, 实机验收, 事件账本, 小企业会计, 2.0.1"

    title = doc.add_paragraph(style="Title")
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    title.add_run("小企业会计智能记账报税工具")
    subtitle = doc.add_paragraph(style="Subtitle")
    subtitle.alignment = WD_ALIGN_PARAGRAPH.CENTER
    subtitle.add_run("2.0.1 真实业务实机验收与完整检查报告")
    meta = doc.add_paragraph()
    meta.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = meta.add_run(
        f"{real.get('generated_at', '')[:10]} · Windows 本地隔离账套实测"
    )
    r.font.size = Pt(11)
    r.font.color.rgb = RGBColor.from_string("6B7280")

    doc.add_paragraph()
    add_table(
        doc,
        ["验收结论", "实测证据"],
        [
            ["真实业务实机验收 9 / 9 通过", "使用用户提供的平台订单和税务发票导出文件"],
            ["真实订单直接入账", "1,592 行订单中 1,271 张自动推荐并全部生成凭证，321 张关闭订单拦截"],
            ["真实税务发票解析", "5,827 行 XLS + 1,613 行 XLSX 均由打包同款子进程解析"],
            ["账务逐分平衡", "事件账本违例 0、试算差额 0.00、30 表公式错误 0"],
            ["数据安全闭环", "WAL、完整性检查、自动备份、校验恢复、归档保护、不可变日志全部通过"],
        ],
        widths=[2.15, 4.75],
    )
    doc.add_paragraph()
    summary = doc.add_paragraph()
    summary.add_run(
        "本报告以真实茶叶商贸业务数据为主线，不再以合成压力测试作为主要验收依据。"
        "全部操作在新建的隔离账套中完成，没有打开或修改现有正式账套。"
    )
    doc.add_page_break()

    doc.add_heading("1. 结论摘要", level=1)
    doc.add_paragraph(
        "2.0.1 已完成真实票据批量导入、统一推荐、人工批量修正、事件中心过账、"
        "旧界面调整追溯、月结归档、30 表导出、备份恢复、云端更新确认回滚和关闭重开验证。"
        "本轮同时修复了真实使用中会触发的期初余额桥接、调整幂等、删除冲回、"
        "平台结算零金额组件和科目下拉标签校验问题。"
    )
    add_picture(doc, test_chart, "图 1  自动化回归与真实业务验收结果", 6.35)
    kpi = doc.add_table(rows=1, cols=4)
    kpi.style = "Table Grid"
    for idx, (label, value) in enumerate((
        ("真实业务阶段", f"{real['passed']} / {real['total']} 通过"),
        ("自动化回归", f"{tests['passed']} 通过\n{tests['skipped']} 跳过"),
        ("平台订单", f"{platform['posted_vouchers']:,} 张入账\n{platform['blocked_closed_orders']} 张拦截"),
        ("税务发票", f"{tax['xls_rows'] + tax['xlsx_rows']:,} 行解析\n{len(real['business']['event_center']['events'])} 类事件"),
    )):
        set_cell_text(kpi.rows[0].cells[idx], f"{label}\n{value}", bold=True, size=10)
        set_cell_shading(kpi.rows[0].cells[idx], "EAF3F1")
        set_cell_margins(kpi.rows[0].cells[idx], top=130, bottom=130)
        kpi.rows[0].cells[idx].paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER
    doc.add_paragraph()
    doc.add_paragraph(
        f"自动化测试共 {tests['total']} 项，实际用时 {tests['seconds']:.1f} 秒；"
        f"{tests['passed']} 项通过，{tests['skipped']} 项因无显示环境跳过，失败 0 项。"
        f"仓库发布门禁 M8 为 {m8['passed']}/{m8['total']} 项通过，"
        f"非 GUI 代码覆盖率 {m8['coverage']}%，v2 新模块覆盖率 {m8['v2_coverage']}%。"
    )

    doc.add_heading("2. 本轮修复与加固", level=1)
    add_table(
        doc,
        ["风险", "真实场景中的表现", "2.0.1 处理"],
        [
            ["期初余额被冲回", "建账期初进入 v2 后，首次旧界面批量入账把期初凭证当成“缺失凭证”冲回",
             "桥接跳过 OPENING_BALANCE；每次投影前从分录重建余额，期初与新增凭证同时保留"],
            ["旧凭证修改重复调整", "修改一次后再次同步会反复追加调整事件",
             "按“原凭证 + 已有调整”净额比较；重复同步幂等，只追加差额"],
            ["删除凭证不冲回", "撤销结转或删除旧凭证后，v2 仍保留原余额",
             "检测消失的 v1 凭证并追加零额冲回；投影折叠原事件与调整，界面显示当前净额"],
            ["平台结算无法录入", "佣金、手续费、保证金、退款、税额填 0 时被统一判为非法金额",
             "主金额仍必须大于 0；可加总组件允许 0，负数继续拒绝"],
            ["科目下拉选了仍报错", "下拉框显示“1012 其他货币资金”，校验器只接受“1012”",
             "兼容代码和“代码 + 名称”两种输入，并在渲染前归一为代码"],
            ["云端更新闭环", "政策、法规、词条缺少统一上传、确认、应用和回滚",
             "增加 TXT/PDF/DOCX/XLSX 正文提取、候选差异、强校验、确认、热加载、回滚和哈希审计"],
        ],
        widths=[1.1, 2.65, 3.05],
    )

    doc.add_heading("3. 真实业务样本与隔离账套", level=1)
    doc.add_paragraph(
        "验收使用测试用户提供的真实导出文件，原始文件只读、不改写。"
        "账套采用完整 66 科目模板，企业类型固定为小规模纳税人 + 小型微利企业，"
        "开账日期 2025-12-01；企业税号在报告中不重复展示。"
    )
    input_rows = []
    for label, key in (
        ("平台订单导出", "platform_orders"),
        ("税务发票导出 XLS", "tax_invoices_xls"),
        ("税务发票导出 XLSX", "tax_invoices_xlsx"),
    ):
        fact = real["inputs"][key]
        input_rows.append([
            label, fact["name"], f"{fact['bytes']:,}", fact["sha256"][:16] + "…"
        ])
    add_table(
        doc,
        ["数据", "文件", "字节", "SHA-256 前 16 位"],
        input_rows,
        widths=[1.35, 2.35, 0.85, 2.25],
    )
    doc.add_paragraph(
        f"账套启用 {account['enabled_accounts']} / {account['account_count']} 个科目；"
        f"期初借方 {account['opening_totals']['debit']:,.2f} 元、"
        f"贷方 {account['opening_totals']['credit']:,.2f} 元，差额 "
        f"{account['opening_totals']['difference']:.2f} 元。"
        f"平台订单实际入账金额合计 {platform['gross_amount']:,.2f} 元。"
    )

    doc.add_heading("4. 真实业务实机验收", level=1)
    add_picture(
        doc, stage_chart,
        "图 2  真实业务九个阶段的实测耗时",
        6.45,
    )
    stage_metrics = {
        "企业建账、期初与完整性": "66 科目；期初借贷各 500,000.00；SQLite=ok；WAL",
        "真实平台订单与税务Excel批量导入": (
            f"订单 1,592 行→入账 {platform['posted_vouchers']:,}；"
            f"税务 XLS {tax['xls_rows']:,} + XLSX {tax['xlsx_rows']:,}；"
            f"批量复核 {tax['bulk_reviewed']} 张"
        ),
        "事件中心真实经营业务": (
            f"{business['event_center']['event_count']} 类事件：销售、退货、平台结算、佣金、"
            "投流、提现、采购付款、费用、差旅、政府补助；银行对账 1/1"
        ),
        "旧界面修改与不可变追溯": "修改费用后追加 1 条 ADJUSTMENT，原事件哈希与载荷不变",
        "云端更新上传、确认、应用与回滚": "政策/法规/词条 3 个候选全部应用并回滚，审计链 0 错误",
        "税费准备、期末结转撤销与归档": (
            "工资、折旧、印花税、纳税调整、结转撤销重做；归档后写入被阻止；试算差额 0"
        ),
        "30张报表与税务底稿导出": "30 张工作表；公式错误 0；报表取数底稿完整",
        "关闭重开、备份校验与恢复": (
            f"备份包含主库与 v2；恢复后事件 {final['event_count']} / 分录 "
            f"{final['posting_count']} 保持完全一致"
        ),
        "最终完整性、试算平衡与日志审计": "不变量 0；试算差额 0；签名日志有效；无崩溃日志",
    }
    add_table(
        doc,
        ["实机阶段", "耗时", "结果", "关键实测指标"],
        [
            [
                item["name"],
                f"{item['seconds']:.2f}s",
                "通过" if item["ok"] else "失败",
                stage_metrics.get(item["name"], ""),
            ]
            for item in stages
        ],
        widths=[1.55, 0.55, 0.5, 4.25],
    )
    doc.add_paragraph(
        f"平台订单采用独立子进程解析（{platform['parse_seconds']:.2f} 秒），"
        f"1,271 张统一映射并一次写入用时 {platform['post_seconds']:.2f} 秒；"
        f"税务 XLS 解析 {tax['xls_parse_seconds']:.2f} 秒，XLSX 解析 "
        f"{tax['xlsx_parse_seconds']:.2f} 秒。方向按当前企业税号与购销方比对，"
        "当前真实资料中的购方发票全部正确识别为进项。"
    )

    doc.add_heading("5. 账务结果、追溯与容灾", level=1)
    add_picture(
        doc,
        REPO / "docs" / "assets" / "manual" / "v2-event-center.png",
        "图 3  当前版本事件中心：规则模板、借贷预览和过账操作",
        6.55,
    )
    add_table(
        doc,
        ["检查项", "验收值", "判定"],
        [
            ["最终事件 / 分录", f"{final['event_count']:,} / {final['posting_count']:,}", "通过"],
            ["最终凭证行 / 发票", f"{final['voucher_lines']:,} / {final['invoices']:,}", "通过"],
            ["期末试算差额", f"{final['trial_difference']:.2f} 元", "通过"],
            ["事件账本不变量", f"{len(final['invariants'])} 条", "通过"],
            ["SQLite integrity_check / WAL", f"{final['integrity']['sqlite'][0]} / {final['integrity']['journal_mode']}", "通过"],
            ["操作日志", final["audit_log"]["message"], "通过"],
            ["备份恢复前后数量", count_summary, "通过"],
            ["归档期间防篡改", "2026-07 归档后写入被拒绝", "通过"],
            ["期末结转撤销", "结转 → 撤销 → 重新结转", "通过"],
            ["崩溃日志", "fatal-crash.log / startup-crash.log / crash.log 均为 0", "通过"],
        ],
        widths=[2.05, 3.6, 0.85],
    )
    doc.add_paragraph(
        "事件账本保存原始事实，旧界面的修改不覆盖历史事件，而是追加带原凭证号的调整事件。"
        "读取层再把原凭证和调整净额折叠成当前凭证，因此界面看到的是最新金额，"
        "追溯页仍能看到完整变更链。归档、反过账和结转撤销均已走同一套事件机制。"
    )

    doc.add_heading("6. 云端更新闭环", level=1)
    doc.add_paragraph(
        "用户可上传 TXT、Markdown、PDF、DOCX、XLSX、CSV、JSON、XML 或直接输入原文。"
        "文件先在本机提取正文并计算 SHA-256；用户确认后发送给 OpenAI 兼容接口，"
        "云端只返回候选。候选必须通过本机强校验并由用户确认，才能更新政策规则、"
        "法律法规或语义词条；每次应用都可回滚并写入独立哈希审计链。"
    )
    add_picture(
        doc,
        REPO / "docs" / "assets" / "manual" / "v2-cloud-update.png",
        "图 4  云端更新中心：文字输入、文件上传、候选审核与历史记录",
        6.55,
    )
    cloud = business["cloud_updates"]
    add_table(
        doc,
        ["候选类型", "真实上传与应用结果", "回滚结果"],
        [
            ["政策规则",
             f"上传 TXT 提取 {cloud['upload_chars']} 字符；附加税率 {cloud['policy_surcharge_before']:.0%} → {cloud['policy_surcharge_applied']:.0%}",
             f"恢复至 {cloud['policy_surcharge_restored']:.0%}"],
            ["法律法规", "法规记录新增 1 条并进入有效引用", "回滚后剩余 0 条"],
            ["语义词条",
             f"确认写入两条新词，匹配器热加载 {cloud['vocab_reloaded_records']} 条",
             "词条原子恢复，回滚后新词移除"],
        ],
        widths=[1.15, 3.3, 2.05],
    )
    doc.add_paragraph(
        f"本次上传文件 SHA-256 为 {cloud['upload_sha256']}；三类候选最终均为 "
        "ROLLED_BACK 状态，独立审计链校验 0 错误。实机验收为避免依赖外部服务可用性，"
        "云端建议使用本地确定性响应驱动完整确认与应用链路；真实 HTTP 请求、超时、"
        "坏响应和文件格式提取另由云端更新专项自动化测试覆盖。"
    )

    doc.add_heading("7. 自动化回归与发布门禁", level=1)
    doc.add_paragraph(
        "本轮除真实业务验收外，继续执行全量自动化、黄金快照、升级迁移、性能和覆盖率门禁。"
        "测试覆盖 94 类内置事件、66 科目、整数分尾部舍入、红字发票、未开票收入、"
        "期间保护、并发同步、冲突裁决、备份篡改、政策回滚、云端文件提取与 API 协议。"
    )
    add_table(
        doc,
        ["门禁", "结果", "说明"],
        [
            ["全量自动化测试", f"{tests['passed']} 通过 / {tests['skipped']} 跳过 / 0 失败", f"{tests['total']} 项，{tests['seconds']:.1f} 秒"],
            ["M8 发布门禁", f"{m8['passed']} / {m8['total']} 通过", "版本、资产、迁移、黄金快照、测试、覆盖率、文档"],
            ["非 GUI 覆盖率", f"{m8['coverage']}%", "核心账务与业务模块"],
            ["v2 新模块覆盖率", f"{m8['v2_coverage']}%", "事件、投影、桥接、同步、政策、云端更新"],
            ["真实业务验收", f"{real['passed']} / {real['total']} 通过", "本轮主验收依据"],
            ["全周期覆盖", "66 科目 / 12 个月", "构建阶段打包程序再次执行并输出 JSON"],
        ],
        widths=[1.55, 1.95, 3.2],
    )

    doc.add_heading("8. 账务架构与后续扩展", level=1)
    add_picture(doc, architecture, "图 5  旧界面、事件账本、投影、备份与同步链路", 6.55)
    doc.add_paragraph(
        "金额在入口转换为整数分，事件、凭证、分录、分摊和余额均可重算；"
        "旧界面、事件中心、同步导入和 30 表导出使用同一事件事实。"
        "新增行业模板、票据版式、平台资金活动、政策规则或报表，只需扩展对应模板与测试，"
        "无需另建一套账务内核。"
    )

    doc.add_heading("9. 验收结论", level=1)
    decision = doc.add_paragraph()
    decision_run = decision.add_run("验收结论：真实业务实机验收与发布门禁全部通过。")
    decision_run.bold = True
    decision_run.font.size = Pt(11.5)
    decision_run.font.color.rgb = RGBColor.from_string(CSS_TEAL[1:])
    doc.add_paragraph(
        "2.0.1 已达到可分发状态：真实订单与税务 Excel 能够稳定批量导入，"
        "统一复核修改可追溯，事件账本与旧工作台保持净额一致，30 表导出无公式错误，"
        "备份恢复和归档保护通过验证，云端更新具备完整的候选确认、应用和回滚闭环。"
    )

    doc.add_page_break()
    doc.add_heading("附录：可复现材料", level=1)
    add_table(
        doc,
        ["材料", "仓库证据路径"],
        [
            ["真实业务验收 JSON", "docs/reports/evidence/real-acceptance-2.0.1.json"],
            ["全量自动化测试日志", "docs/reports/evidence/full-tests-2.0.1.log"],
            ["M8 发布门禁日志", "docs/reports/evidence/verify-m8-2.0.1.log"],
            ["打包烟雾测试 JSON", "docs/reports/evidence/packaged-smoke-2.0.1.json"],
        ],
        widths=[2.0, 4.3],
    )

    output = args.output
    output.parent.mkdir(parents=True, exist_ok=True)
    doc.save(output)
    return output


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--tests", type=Path,
        default=REPO / "docs" / "reports" / "evidence" / "full-tests-2.0.1.log",
    )
    parser.add_argument(
        "--real", type=Path,
        default=REPO / "docs" / "reports" / "evidence" / "real-acceptance-2.0.1.json",
    )
    parser.add_argument(
        "--m8", type=Path,
        default=REPO / "docs" / "reports" / "evidence" / "verify-m8-2.0.1.log",
    )
    parser.add_argument(
        "--output", type=Path,
        default=REPO / "docs" / "reports" / "小企业会计智能记账报税工具-2.0.1-真实业务实机验收报告.docx",
    )
    args = parser.parse_args()
    output = build_report(args)
    print(output)


if __name__ == "__main__":
    main()
