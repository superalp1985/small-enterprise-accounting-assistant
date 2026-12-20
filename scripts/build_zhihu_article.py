#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build the illustrated Zhihu article, charts and standalone cover image."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Iterable

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.shared import Inches, Pt, RGBColor


REPO = Path(__file__).resolve().parents[1]
ARTICLE_ROOT = REPO / "docs" / "articles" / "知乎-2.0.1"
ASSETS = ARTICLE_ROOT / "assets"
EVIDENCE = REPO / "docs" / "reports" / "evidence" / "real-acceptance-2.0.1.json"
COVER_RAW = ASSETS / "dream2-cover-raw.png"
COVER_FINAL = ARTICLE_ROOT / "知乎标题图-2.0.1.png"
MARKDOWN = ARTICLE_ROOT / "知乎文章-2.0.1.md"
OUTPUT_DOCX = ARTICLE_ROOT / "我把一人公司的账做成财税工作站-知乎文章-2.0.1.docx"

NAVY = "#0B1730"
DEEP_BLUE = "#12305A"
TEAL = "#13B8A6"
CYAN = "#56D8FF"
GOLD = "#F2C76B"
WHITE = "#FFFFFF"
TEXT = "#26354A"
MUTED = "#66758B"
RED = "#EF6A6A"

FONT_REGULAR = r"C:\Windows\Fonts\msyh.ttc"
FONT_BOLD = r"C:\Windows\Fonts\msyhbd.ttc"
FONT_MONO = "Consolas"


def configure_matplotlib():
    plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False


def _load_evidence() -> dict:
    if EVIDENCE.exists():
        return json.loads(EVIDENCE.read_text(encoding="utf-8"))
    return {}


def _wrap(text: str, every: int = 16) -> str:
    lines = []
    for segment in str(text).split("\n"):
        while len(segment) > every:
            lines.append(segment[:every])
            segment = segment[every:]
        lines.append(segment)
    return "\n".join(lines)


def make_comparison_chart(path: Path):
    fig, ax = plt.subplots(figsize=(13.0, 8.7), dpi=190)
    fig.patch.set_facecolor(NAVY)
    ax.set_facecolor(NAVY)
    ax.set_xlim(0, 14)
    ax.set_ylim(0, 9.2)
    ax.axis("off")

    def card(x, y, w, h, fc, ec, lw=1.0, radius=0.13, alpha=1.0):
        patch = FancyBboxPatch(
            (x, y), w, h,
            boxstyle=f"round,pad=0.018,rounding_size={radius}",
            linewidth=lw, edgecolor=ec, facecolor=fc, alpha=alpha,
        )
        ax.add_patch(patch)

    ax.text(0.45, 8.78, "传统财务软件  vs  小企业会计智能记账报税工具",
            fontsize=19, weight="bold", color=WHITE, va="top")
    ax.text(0.47, 8.42,
            "同一个会计目标，两套完全不同的工作范式：一个围着凭证转，一个让业务事件自动长成账。",
            fontsize=10.5, color="#9DB5CC", va="top")

    x_dim, w_dim = 0.38, 1.38
    x_old, w_old = 1.98, 3.92
    x_new, w_new = 6.35, 7.25
    card(x_old, 7.45, w_old, 0.62, "#24354D", "#52677F")
    card(x_new, 7.45, w_new, 0.62, "#0C5C66", TEAL, lw=1.7)
    ax.text(x_old + w_old / 2, 7.76, "传统财务软件 · 凭证中心",
            ha="center", va="center", fontsize=12.5, weight="bold", color="#C8D4E2")
    ax.text(x_new + w_new / 2, 7.76, "小企业会计工具 2.0.1 · 事件中心",
            ha="center", va="center", fontsize=13.0, weight="bold", color=WHITE)

    rows = [
        ("工作入口", "菜单 → 科目 → 凭证", "票据 / 订单 / 流水 / 一句话，直接进入识别管线"),
        ("账务真相", "凭证记录业务结果", "事件是真相，凭证、余额、报表全部自动派生"),
        ("金额内核", "金额字段 + 人工核对尾差", "整数分计算 + 舍入事件 + 分摊守恒 + 余额不变量"),
        ("追溯深度", "报表 → 科目 → 凭证", "报表单元格 → 凭证腿 → 事件 → 原始单据，一分钱穿透"),
        ("平台电商", "通用应收应付科目人工拆分", "订单、结算、佣金、退款、投流、提现专属语义建模"),
        ("税务交付", "多张报表来回搬运汇总", "一次导出 30 张联动工作表：财务报表 + 报税底稿"),
        ("政策更新", "等待软件版本升级", "云端给候选 → 本机强校验 → 用户确认 / 回滚 / 热加载"),
        ("多端协同", "账套文件复制流转", "同步中枢 + U 盘迁移包 + 增量合并 + 冲突裁决"),
    ]
    top = 7.15
    step = 0.77
    h = 0.64
    for idx, (dim, old, new) in enumerate(rows):
        y = top - idx * step - h
        card(x_dim, y, w_dim, h, "#162944", "#2F4967", radius=0.10)
        card(x_old, y, w_old, h, "#18283D", "#30465F", radius=0.10)
        card(x_new, y, w_new, h, "#0D2F43", "#1FA99A", lw=1.2, radius=0.10)
        ax.text(x_dim + w_dim / 2, y + h / 2, dim, ha="center", va="center",
                fontsize=10.2, weight="bold", color=GOLD)
        ax.text(x_old + 0.18, y + h / 2, old, ha="left", va="center",
                fontsize=10.2, color="#B9C7D7")
        ax.scatter([x_new + 0.17], [y + h / 2], s=24, color=GOLD, zorder=5)
        ax.text(x_new + 0.31, y + h / 2, new, ha="left", va="center",
                fontsize=10.55, weight="bold", color="#E8FBFA")
        arrow = FancyArrowPatch(
            (x_old + w_old + 0.04, y + h / 2),
            (x_new - 0.04, y + h / 2),
            arrowstyle="-|>", mutation_scale=11, lw=1.05, color="#46C8BE",
        )
        ax.add_patch(arrow)

    card(0.4, 0.22, 13.2, 0.54, "#0A2539", "#236B78", radius=0.10)
    ax.text(7.0, 0.49,
            "核心变化：从“人来适应软件”升级为“业务事件自动长成凭证、报表和报税底稿”",
            ha="center", va="center", fontsize=11.5, weight="bold", color="#D8F6F2")
    fig.savefig(path, bbox_inches="tight", facecolor=fig.get_facecolor())
    plt.close(fig)


def make_pipeline_chart(path: Path):
    fig, ax = plt.subplots(figsize=(13.2, 7.25), dpi=190)
    fig.patch.set_facecolor(NAVY)
    ax.set_facecolor(NAVY)
    ax.set_xlim(0, 13.2)
    ax.set_ylim(0, 7.25)
    ax.axis("off")
    ax.text(6.6, 6.92, "一笔业务如何走完六站：从原始票据到 30 张报税底稿",
            ha="center", va="top", fontsize=18.5, weight="bold", color=WHITE)
    ax.text(6.6, 6.48,
            "OCR、平台订单、语义对齐、事件账本、财税计算和 Excel 交付全部在一条本地优先流水线里完成。",
            ha="center", va="top", fontsize=10.4, color="#9DB5CC")

    stages = [
        ("01", "票据入口", ["图片 / PDF 发票", "税务 XLS / XLSX", "平台订单 / 银行流水", "一句话业务描述"], "#189BA8"),
        ("02", "统一识别", ["RapidOCR\n新旧版式", "子进程解析防闪退", "订单状态自动分流", "批量复核与草稿"], "#1C8BA7"),
        ("03", "语义对齐", ["四层词库 + 消歧", "Qwen3.5 2B 本地", "规则依据 + 推荐理由", "人工批量改科目"], "#2776A3"),
        ("04", "事件账本", ["94 类事件 / 17 组", "整数分与舍入事件", "哈希链不可变记录", "调整 / 冲销\n/ 自定义"], "#2D6396"),
        ("05", "财税派生", ["凭证 / 明细账\n/ 余额", "现金流自动分类", "增值税 / 所得税\n/ 个税", "工资 / 折旧 / 税费"], "#36558B"),
        ("06", "30 表交付", ["三大财务报表", "总账 / 明细账\n/ 日记账", "报税准备与政策依据", "公式联动可追溯"], "#514D82"),
    ]
    n = len(stages)
    gap = 0.25
    x0 = 0.35
    w = (13.2 - 2 * x0 - (n - 1) * gap) / n
    y, h = 1.62, 4.25
    for i, (num, title, lines, color) in enumerate(stages):
        x = x0 + i * (w + gap)
        patch = FancyBboxPatch(
            (x, y), w, h, boxstyle="round,pad=0.025,rounding_size=0.13",
            facecolor="#102840", edgecolor=color, linewidth=1.6,
        )
        ax.add_patch(patch)
        ax.add_patch(plt.Circle((x + w / 2, y + h - 0.34), 0.23,
                                color=color, zorder=5))
        ax.text(x + w / 2, y + h - 0.35, num, ha="center", va="center",
                fontsize=9.5, weight="bold", color=WHITE, zorder=6)
        ax.text(x + w / 2, y + h - 0.95, title, ha="center", va="center",
                fontsize=12.6, weight="bold", color=WHITE)
        ax.plot([x + 0.20, x + w - 0.20], [y + h - 1.24, y + h - 1.24],
                color=color, lw=1.0, alpha=0.9)
        for j, line in enumerate(lines):
            ax.text(x + w / 2, y + h - 1.58 - j * 0.54, _wrap(line, 15),
                    ha="center", va="center", fontsize=8.5, color="#C6D6E5",
                    linespacing=1.2)
        if i < n - 1:
            arr = FancyArrowPatch(
                (x + w + 0.025, y + h / 2),
                (x + w + gap - 0.025, y + h / 2),
                arrowstyle="-|>", mutation_scale=11, lw=1.25, color=GOLD,
            )
            ax.add_patch(arr)

    metrics = [
        ("66", "完整会计科目"),
        ("94", "内置事件类型"),
        ("30", "联动 Excel 工作表"),
        ("760", "自动化测试用例"),
        ("0", "真实验收账本违例"),
    ]
    card_y = 0.42
    card_h = 0.83
    card_w = 2.30
    start_x = (13.2 - len(metrics) * card_w - (len(metrics) - 1) * 0.18) / 2
    for i, (value, label) in enumerate(metrics):
        x = start_x + i * (card_w + 0.18)
        patch = FancyBboxPatch(
            (x, card_y), card_w, card_h,
            boxstyle="round,pad=0.02,rounding_size=0.12",
            facecolor="#0C263D", edgecolor="#235A6C", linewidth=1.0,
        )
        ax.add_patch(patch)
        ax.text(x + 0.30, card_y + 0.43, value, ha="left", va="center",
                fontsize=18, weight="bold", color=GOLD)
        ax.text(x + 1.05, card_y + 0.43, label, ha="left", va="center",
                fontsize=9.8, color="#D5E2EF")
    fig.savefig(path, bbox_inches="tight", facecolor=fig.get_facecolor())
    plt.close(fig)


def make_scorecard_chart(path: Path, evidence: dict):
    final = evidence.get("final_state") or {}
    business = evidence.get("business") or {}
    platform = business.get("platform") or {}
    tax = business.get("tax_invoices") or {}
    fig, ax = plt.subplots(figsize=(13.0, 8.4), dpi=190)
    fig.patch.set_facecolor(NAVY)
    ax.set_facecolor(NAVY)
    ax.set_xlim(0, 13)
    ax.set_ylim(0, 8.4)
    ax.axis("off")
    ax.text(6.5, 8.08, "2.0.1 真实业务实机验收成绩单",
            ha="center", va="top", fontsize=20, weight="bold", color=WHITE)
    ax.text(6.5, 7.72,
            "不是概念演示：真实订单、真实税务导出、真实经营事件，一路跑到 30 张报税底稿。",
            ha="center", va="top", fontsize=10.8, color="#9DB5CC")
    cards = [
        ("01", "真实平台订单",
         f"{platform.get('rows', 1592):,} 行",
         f"{platform.get('posted_vouchers', 1271):,} 张成功入账\n{platform.get('blocked_closed_orders', 321)} 张关闭/无效订单拦截",
         CYAN),
        ("02", "真实税务导出",
         f"{tax.get('xls_rows', 5827) + tax.get('xlsx_rows', 1613):,} 行",
         f"{tax.get('xls_rows', 5827):,} 行 XLS + {tax.get('xlsx_rows', 1613):,} 行 XLSX\n子进程稳定解析",
         TEAL),
        ("03", "事件账本",
         f"{final.get('event_count', 1488):,} 事件",
         f"{final.get('posting_count', 2991):,} 条分录\n0 不变量违例 · 试算差额 0.00",
         "#6DB5FF"),
        ("04", "精度与报表",
         f"{final.get('trial_difference', 0.0):.2f} 差额",
         "30 张表 · 公式错误 0\n备份恢复逐项一致",
         GOLD),
        ("05", "工程化门禁",
         "760 项测试",
         "M8 15/15 · 0 失败\n覆盖率 88% / v2 91%",
         "#EF967E"),
        ("06", "打包版全周期",
         "66 科目 × 12 个月",
         "烟雾测试通过\n全账户覆盖 · 真实可执行程序",
         "#B494FF"),
    ]
    x_positions = [0.42, 4.49, 8.56]
    y_positions = [4.22, 0.72]
    w, h = 3.78, 2.90
    for idx, (num, title, big, detail, color) in enumerate(cards):
        x = x_positions[idx % 3]
        y = y_positions[idx // 3]
        patch = FancyBboxPatch(
            (x, y), w, h, boxstyle="round,pad=0.025,rounding_size=0.15",
            facecolor="#0F263F", edgecolor=color, linewidth=1.45,
        )
        ax.add_patch(patch)
        ax.add_patch(plt.Circle((x + 0.46, y + h - 0.45), 0.25, color=color))
        ax.text(x + 0.46, y + h - 0.46, num, ha="center", va="center",
                fontsize=9.0, weight="bold", color=NAVY)
        ax.text(x + 0.85, y + h - 0.46, title, ha="left", va="center",
                fontsize=12.5, weight="bold", color=WHITE)
        ax.text(x + 0.30, y + h - 1.22, big, ha="left", va="center",
                fontsize=22, weight="bold", color=color)
        ax.text(x + 0.30, y + h - 1.88, detail,
                ha="left", va="top", fontsize=9.5, color="#C8D7E7",
                linespacing=1.45)
        ax.plot([x + 0.30, x + w - 0.30], [y + 0.24, y + 0.24],
                color=color, lw=0.9, alpha=0.45)
    ax.text(6.5, 0.36,
            "小企业会计智能记账报税工具 2.0.1  ·  Windows 本地离线版  ·  Apache 2.0 开源",
            ha="center", va="center", fontsize=11.0, weight="bold", color=GOLD)
    fig.savefig(path, bbox_inches="tight", facecolor=fig.get_facecolor())
    plt.close(fig)


def build_cover(raw_path: Path, output_path: Path):
    source = Image.open(raw_path).convert("RGB")
    sw, sh = source.size
    target_ratio = 16 / 9
    crop_h = int(sw / target_ratio)
    top = max(0, int((sh - crop_h) * 0.42))
    source = source.crop((0, top, sw, min(sh, top + crop_h)))
    source = source.resize((1600, 900), Image.Resampling.LANCZOS).convert("RGBA")

    overlay = Image.new("RGBA", source.size, (0, 0, 0, 0))
    px = overlay.load()
    for x in range(1600):
        if x <= 760:
            alpha = 246
        elif x < 1120:
            alpha = int(246 * (1 - (x - 760) / 360) ** 1.2)
        else:
            alpha = 0
        shade = int(8 + 8 * (x / 1600))
        for y in range(900):
            px[x, y] = (4, 15, 33, alpha)
        # soften alpha slightly toward bottom
    overlay = overlay.filter(ImageFilter.GaussianBlur(6))
    canvas = Image.alpha_composite(source, overlay)
    draw = ImageDraw.Draw(canvas, "RGBA")

    def font(path, size):
        return ImageFont.truetype(path, size=size)

    f_badge = font(FONT_BOLD, 25)
    f_title = font(FONT_BOLD, 67)
    f_sub = font(FONT_BOLD, 29)
    f_body = font(FONT_REGULAR, 25)
    f_pill = font(FONT_BOLD, 21)

    x = 86
    # top badge
    badge_text = "小企业会计智能记账报税工具  ·  2.0.1"
    badge_box = draw.textbbox((0, 0), badge_text, font=f_badge)
    bw = badge_box[2] - badge_box[0]
    draw.rounded_rectangle((x, 82, x + bw + 44, 136), radius=27,
                           fill=(10, 55, 70, 220), outline=(86, 216, 255, 170), width=2)
    draw.text((x + 22, 94), badge_text, font=f_badge, fill=(211, 248, 255, 255))
    # accent bar and headline
    draw.rounded_rectangle((x, 174, x + 8, 443), radius=4, fill=(19, 184, 166, 255))
    draw.text((x + 30, 170), "我把一人公司的账", font=f_title, fill=(255, 255, 255, 255))
    draw.text((x + 30, 260), "做成了一台", font=f_title, fill=(255, 255, 255, 255))
    draw.text((x + 30, 350), "本地财税工作站", font=f_title, fill=(242, 199, 107, 255))
    # subtitle
    draw.text((x + 4, 492), "票据 × 平台订单 × 事件账本 × 30 张报税底稿",
              font=f_sub, fill=(220, 248, 246, 255))
    draw.text((x + 4, 555), "从一张票、一笔订单、一句人话，",
              font=f_body, fill=(213, 224, 235, 255))
    draw.text((x + 4, 596), "到一套可追溯的财务与税务工作底稿",
              font=f_body, fill=(213, 224, 235, 255))
    # bottom pills
    pills = ["本地优先", "Apache 2.0 开源", "Windows 离线安装"]
    px_cursor = x + 4
    for text in pills:
        bbox = draw.textbbox((0, 0), text, font=f_pill)
        pw = bbox[2] - bbox[0]
        draw.rounded_rectangle((px_cursor, 742, px_cursor + pw + 38, 792),
                               radius=24, fill=(7, 26, 46, 225),
                               outline=(242, 199, 107, 175), width=2)
        draw.text((px_cursor + 19, 752), text, font=f_pill, fill=(255, 241, 204, 255))
        px_cursor += pw + 56
    # subtle bottom gradient line
    draw.rectangle((0, 875, 1600, 900), fill=(3, 11, 24, 185))
    draw.text((x + 4, 861), "从业务语言，到会计事实。", font=font(FONT_REGULAR, 18),
              fill=(157, 181, 204, 235))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(output_path, quality=95)


def _set_cell_shading(cell, fill: str):
    tc_pr = cell._tc.get_or_add_tcPr()
    shd = tc_pr.find(qn("w:shd"))
    if shd is None:
        shd = OxmlElement("w:shd")
        tc_pr.append(shd)
    shd.set(qn("w:fill"), fill)


def _set_cell_margins(cell, top=90, start=110, bottom=90, end=110):
    tc_pr = cell._tc.get_or_add_tcPr()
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


def _set_paragraph_shading(paragraph, fill: str):
    p_pr = paragraph._p.get_or_add_pPr()
    shd = p_pr.find(qn("w:shd"))
    if shd is None:
        shd = OxmlElement("w:shd")
        p_pr.append(shd)
    shd.set(qn("w:fill"), fill)


def _set_paragraph_border(paragraph, color: str, left=True):
    p_pr = paragraph._p.get_or_add_pPr()
    p_bdr = p_pr.find(qn("w:pBdr"))
    if p_bdr is None:
        p_bdr = OxmlElement("w:pBdr")
        p_pr.append(p_bdr)
    side = OxmlElement("w:left")
    side.set(qn("w:val"), "single")
    side.set(qn("w:sz"), "24")
    side.set(qn("w:space"), "8")
    side.set(qn("w:color"), color)
    p_bdr.append(side)


def _add_page_number(paragraph, footer_label: str):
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


def _add_hyperlink(paragraph, text: str, url: str, color: str = "166D8D"):
    part = paragraph.part
    r_id = part.relate_to(url, RT.HYPERLINK, is_external=True)
    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.set(qn("r:id"), r_id)
    new_run = OxmlElement("w:r")
    r_pr = OxmlElement("w:rPr")
    c = OxmlElement("w:color")
    c.set(qn("w:val"), color)
    r_pr.append(c)
    u = OxmlElement("w:u")
    u.set(qn("w:val"), "single")
    r_pr.append(u)
    new_run.append(r_pr)
    text_node = OxmlElement("w:t")
    text_node.text = text
    new_run.append(text_node)
    hyperlink.append(new_run)
    paragraph._p.append(hyperlink)


INLINE_PATTERN = re.compile(r"(\*\*.*?\*\*|`.*?`|\[.*?\]\(.*?\))")


def _add_inline_runs(paragraph, text: str, *, size=10.5, color=TEXT, font_name="Microsoft YaHei"):
    pos = 0
    for match in INLINE_PATTERN.finditer(text):
        if match.start() > pos:
            run = paragraph.add_run(text[pos:match.start()])
            run.font.name = font_name
            run._element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")
            run.font.size = Pt(size)
            run.font.color.rgb = RGBColor.from_string(color.lstrip("#"))
        token = match.group(0)
        if token.startswith("**") and token.endswith("**"):
            run = paragraph.add_run(token[2:-2])
            run.bold = True
            run.font.name = font_name
            run._element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")
            run.font.size = Pt(size)
            run.font.color.rgb = RGBColor.from_string(color.lstrip("#"))
        elif token.startswith("`") and token.endswith("`"):
            run = paragraph.add_run(token[1:-1])
            run.font.name = FONT_MONO
            run._element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")
            run.font.size = Pt(max(8.5, size - 0.6))
            run.font.color.rgb = RGBColor.from_string("1A6B78")
        else:
            label_end = token.find("](")
            label = token[1:label_end]
            url = token[label_end + 2:-1]
            _add_hyperlink(paragraph, label, url)
        pos = match.end()
    if pos < len(text):
        run = paragraph.add_run(text[pos:])
        run.font.name = font_name
        run._element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")
        run.font.size = Pt(size)
        run.font.color.rgb = RGBColor.from_string(color.lstrip("#"))


def _configure_document(doc: Document):
    section = doc.sections[0]
    section.top_margin = Inches(0.72)
    section.bottom_margin = Inches(0.68)
    section.left_margin = Inches(0.78)
    section.right_margin = Inches(0.74)
    section.header_distance = Inches(0.25)
    section.footer_distance = Inches(0.3)
    styles = doc.styles
    for name in ("Normal", "Title", "Subtitle", "Heading 1", "Heading 2", "Heading 3"):
        style = styles[name]
        style.font.name = "Times New Roman"
        style._element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")
        if name == "Normal":
            style.font.size = Pt(10.5)
            style.font.color.rgb = RGBColor.from_string(TEXT.lstrip("#"))
            style.paragraph_format.line_spacing = 1.28
            style.paragraph_format.space_after = Pt(7)
        elif name == "Title":
            style.font.size = Pt(25)
            style.font.bold = True
            style.font.color.rgb = RGBColor.from_string(NAVY.lstrip("#"))
            style.paragraph_format.space_after = Pt(8)
        elif name == "Subtitle":
            style.font.size = Pt(12.5)
            style.font.color.rgb = RGBColor.from_string(DEEP_BLUE.lstrip("#"))
        elif name == "Heading 1":
            style.font.size = Pt(17)
            style.font.bold = True
            style.font.color.rgb = RGBColor.from_string(NAVY.lstrip("#"))
            style.paragraph_format.space_before = Pt(16)
            style.paragraph_format.space_after = Pt(8)
            style.paragraph_format.keep_with_next = True
        elif name == "Heading 2":
            style.font.size = Pt(13)
            style.font.bold = True
            style.font.color.rgb = RGBColor.from_string("117A83")
            style.paragraph_format.space_before = Pt(10)
            style.paragraph_format.space_after = Pt(4)
            style.paragraph_format.keep_with_next = True
    footer = section.footer.paragraphs[0]
    _add_page_number(footer, "我把一人公司的账，做成一台本地财税工作站 · 2.0.1")


def _style_table(table):
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = True
    for row_index, row in enumerate(table.rows):
        tr_pr = row._tr.get_or_add_trPr()
        tr_pr.append(OxmlElement("w:cantSplit"))
        if row_index == 0:
            tr_pr.append(OxmlElement("w:tblHeader"))
        for cell in row.cells:
            _set_cell_margins(cell)
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            if row_index == 0:
                _set_cell_shading(cell, DEEP_BLUE.lstrip("#"))
                for run in cell.paragraphs[0].runs:
                    run.bold = True
                    run.font.color.rgb = RGBColor(255, 255, 255)
            elif row_index % 2 == 0:
                _set_cell_shading(cell, "EFF7F6")
            else:
                _set_cell_shading(cell, "FFFFFF")


def _add_md_table(doc: Document, rows: list[list[str]]):
    if not rows:
        return
    cols = len(rows[0])
    table = doc.add_table(rows=1, cols=cols)
    table.style = "Table Grid"
    for idx, value in enumerate(rows[0]):
        cell = table.rows[0].cells[idx]
        cell.text = ""
        p = cell.paragraphs[0]
        _add_inline_runs(p, value, size=9.3, color=WHITE)
        for run in p.runs:
            run.bold = True
    for row in rows[1:]:
        cells = table.add_row().cells
        for idx, value in enumerate(row):
            cells[idx].text = ""
            _add_inline_runs(cells[idx].paragraphs[0], value, size=9.1, color=TEXT)
    _style_table(table)
    doc.add_paragraph().paragraph_format.space_after = Pt(1)


def _add_image(doc: Document, image_name: str, caption: str):
    path = ASSETS / image_name
    if not path.exists():
        raise FileNotFoundError(path)
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.add_run().add_picture(str(path), width=Inches(6.55))
    p.paragraph_format.space_after = Pt(3)
    if caption:
        cp = doc.add_paragraph()
        cp.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run = cp.add_run(caption)
        run.italic = True
        run.font.size = Pt(8.8)
        run.font.color.rgb = RGBColor.from_string("67788C")
        cp.paragraph_format.space_after = Pt(9)


def _add_code_block(doc: Document, code: str):
    p = doc.add_paragraph()
    _set_paragraph_shading(p, "0D2038")
    p.paragraph_format.left_indent = Inches(0.18)
    p.paragraph_format.right_indent = Inches(0.18)
    p.paragraph_format.space_before = Pt(5)
    p.paragraph_format.space_after = Pt(9)
    lines = code.rstrip().splitlines()
    for idx, line in enumerate(lines):
        run = p.add_run(line)
        run.font.name = FONT_MONO
        run._element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")
        run.font.size = Pt(8.5)
        run.font.color.rgb = RGBColor.from_string("D7F5F1")
        if idx < len(lines) - 1:
            run.add_break()


def _add_callout(doc: Document, text: str):
    p = doc.add_paragraph()
    _set_paragraph_shading(p, "EAF7F5")
    _set_paragraph_border(p, "13B8A6")
    p.paragraph_format.left_indent = Inches(0.16)
    p.paragraph_format.right_indent = Inches(0.16)
    p.paragraph_format.space_before = Pt(5)
    p.paragraph_format.space_after = Pt(9)
    _add_inline_runs(p, text, size=10.5, color="174A54")


def parse_markdown_blocks(text: str):
    lines = text.splitlines()
    blocks = []
    i = 0
    image_re = re.compile(r"^\[\[IMAGE:([^|]+)\|(.*)\]\]$")
    while i < len(lines):
        line = lines[i].rstrip()
        if not line.strip():
            i += 1
            continue
        if line.startswith("```"):
            i += 1
            code = []
            while i < len(lines) and not lines[i].startswith("```"):
                code.append(lines[i])
                i += 1
            i += 1
            blocks.append(("code", "\n".join(code)))
            continue
        m = image_re.match(line)
        if m:
            blocks.append(("image", (m.group(1), m.group(2))))
            i += 1
            continue
        if line.startswith("|") and i + 1 < len(lines) and re.match(r"^\|[\s:|-]+\|$", lines[i + 1].strip()):
            table_rows = []
            header = [c.strip() for c in line.strip().strip("|").split("|")]
            table_rows.append(header)
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                table_rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            blocks.append(("table", table_rows))
            continue
        if line.startswith("### "):
            blocks.append(("h3", line[4:].strip()))
            i += 1
            continue
        if line.startswith("## "):
            blocks.append(("h2", line[3:].strip()))
            i += 1
            continue
        if line.startswith("# "):
            blocks.append(("h1", line[2:].strip()))
            i += 1
            continue
        if line.startswith("> "):
            blocks.append(("callout", line[2:].strip()))
            i += 1
            continue
        if line.startswith("- "):
            items = []
            while i < len(lines) and lines[i].startswith("- "):
                items.append(lines[i][2:].strip())
                i += 1
            blocks.append(("bullets", items))
            continue
        if re.match(r"^\d+\.\s+", line):
            items = []
            while i < len(lines) and re.match(r"^\d+\.\s+", lines[i]):
                items.append(re.sub(r"^\d+\.\s+", "", lines[i]).strip())
                i += 1
            blocks.append(("numbers", items))
            continue
        # paragraph: join consecutive plain lines until a special block
        para = [line.strip()]
        i += 1
        while i < len(lines):
            nxt = lines[i].rstrip()
            if (not nxt.strip() or nxt.startswith(("# ", "## ", "### ", "> ", "- ", "```", "[["))
                    or nxt.startswith("|") or re.match(r"^\d+\.\s+", nxt)):
                break
            para.append(nxt.strip())
            i += 1
        blocks.append(("p", " ".join(para)))
    return blocks


def build_docx(markdown_text: str, output: Path):
    doc = Document()
    _configure_document(doc)
    doc.core_properties.title = "我把一人公司的账，做成了一台会理解业务的本地财税工作站"
    doc.core_properties.subject = "小企业会计智能记账报税工具 2.0.1 知乎文章"
    doc.core_properties.author = "小企业会计项目"
    doc.core_properties.keywords = "一人公司, 小企业会计, 事件账本, OCR, 语义对齐, 自动记账, 报税底稿"

    blocks = parse_markdown_blocks(markdown_text)
    first_h1 = True
    for kind, value in blocks:
        if kind == "h1":
            p = doc.add_paragraph(style="Title")
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER if first_h1 else WD_ALIGN_PARAGRAPH.LEFT
            p.add_run(value)
            first_h1 = False
        elif kind == "h2":
            p = doc.add_paragraph(style="Heading 1")
            p.add_run(value)
        elif kind == "h3":
            p = doc.add_paragraph(style="Heading 2")
            p.add_run(value)
        elif kind == "p":
            p = doc.add_paragraph()
            _add_inline_runs(p, value)
        elif kind == "callout":
            _add_callout(doc, value)
        elif kind == "bullets":
            for item in value:
                p = doc.add_paragraph(style="List Bullet")
                _add_inline_runs(p, item)
        elif kind == "numbers":
            for item in value:
                p = doc.add_paragraph(style="List Number")
                _add_inline_runs(p, item)
        elif kind == "table":
            _add_md_table(doc, value)
        elif kind == "code":
            _add_code_block(doc, value)
        elif kind == "image":
            image_name, caption = value
            _add_image(doc, image_name, caption)
    output.parent.mkdir(parents=True, exist_ok=True)
    doc.save(output)


def main():
    configure_matplotlib()
    ARTICLE_ROOT.mkdir(parents=True, exist_ok=True)
    ASSETS.mkdir(parents=True, exist_ok=True)
    evidence = _load_evidence()
    make_comparison_chart(ASSETS / "chart-01-传统财务软件对比.png")
    make_pipeline_chart(ASSETS / "chart-02-业务自动化流水线.png")
    make_scorecard_chart(ASSETS / "chart-03-真实验收成绩单.png", evidence)
    build_cover(COVER_RAW, COVER_FINAL)
    markdown_text = MARKDOWN.read_text(encoding="utf-8")
    build_docx(markdown_text, OUTPUT_DOCX)
    print(OUTPUT_DOCX)
    print(COVER_FINAL)


if __name__ == "__main__":
    main()
