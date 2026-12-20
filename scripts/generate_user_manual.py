#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generate the illustrated 2.0.2 full-cycle user manual."""
from __future__ import annotations

from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Inches, Pt, RGBColor

from generate_test_report import (
    CSS_BLUE,
    CSS_NAVY,
    CSS_TEAL,
    add_picture,
    add_table,
    configure_document,
)


REPO = Path(__file__).resolve().parents[1]
ASSETS = REPO / "docs" / "assets"
SHOTS = ASSETS / "manual"
VERSION = "2.0.2"


def hyperlink_text(paragraph, text: str, color: str = CSS_BLUE):
    run = paragraph.add_run(text)
    run.bold = True
    run.font.color.rgb = RGBColor.from_string(color[1:])


def step(doc: Document, number: int, title: str, body: str):
    paragraph = doc.add_paragraph()
    paragraph.style = doc.styles["Heading 2"]
    paragraph.add_run(f"{number}. {title}")
    doc.add_paragraph(body)


def build_manual(output: Path) -> Path:
    doc = Document()
    configure_document(doc, footer_label=f"小企业会计智能记账报税工具 · {VERSION} 全周期使用说明")
    doc.core_properties.title = f"小企业会计智能记账报税工具 {VERSION} 全周期使用说明"
    doc.core_properties.subject = "从建账到报税底稿导出的一人公司全周期教程"
    doc.core_properties.author = "项目维护团队"
    doc.core_properties.keywords = "小企业会计, 事件账本, OCR, 自动记账, 报税准备"

    title = doc.add_paragraph(style="Title")
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    title.add_run("小企业会计智能记账报税工具")
    subtitle = doc.add_paragraph(style="Subtitle")
    subtitle.alignment = WD_ALIGN_PARAGRAPH.CENTER
    subtitle.add_run(f"{VERSION} 全周期使用说明书")
    meta = doc.add_paragraph()
    meta.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = meta.add_run("从首次建账到 30 张报税底稿 · Windows 本地版")
    run.font.color.rgb = RGBColor.from_string("6B7280")
    add_picture(
        doc,
        ASSETS / "readme-hero-gpt-image2.png",
        "图 0  2.0 事件账本与 AI 财税工作台",
        6.55,
    )
    doc.add_page_break()

    doc.add_heading("开始之前：准备四类资料", level=1)
    add_table(
        doc,
        ["资料", "用途", "准备时点"],
        [
            ["企业名称和统一社会信用代码", "账套身份、票据匹配、报表抬头", "第一次启动"],
            ["开账日期与期初余额", "确定账套起点，保护历史期间", "开始使用前"],
            ["票据图片、PDF 或税务 Excel", "批量识别、去重、科目推荐和入账", "日常经营"],
            ["平台订单与银行流水", "平台收入、结算、推广费和银行对账", "每周或月末"],
        ],
        widths=[2.05, 2.65, 1.35],
    )
    doc.add_paragraph(
        "新手不需要先学完会计。按照本说明书从上到下操作一遍，即可完成建账、录票、"
        "票据与平台订单导入、记账、对账、月末结转、税费计提、全周期报表导出和备份。"
    )
    doc.add_heading("全周期路线图", level=1)
    add_table(
        doc,
        ["阶段", "你要做的事", "软件自动完成"],
        [
            ["1 首次设置", "创建本机账户，确认企业资料", "固定小企业会计准则与税率预设"],
            ["2 票据导入", "选择图片、PDF 和税务 Excel", "OCR、解析、去重、科目推荐、进入复核队列"],
            ["3 平台订单", "导入平台订单 Excel", "识别成功、关闭、退款、佣金和待结算"],
            ["4 日常记账", "一句话或完整手工录入", "借贷规则、价税分离、凭证预览、入账"],
            ["5 事件中心", "选择事件并填写参数", "生成不可变事件、凭证腿、分摊和追溯链"],
            ["6 对账资产", "录入期初、银行、工资和固定资产", "对账、折旧、工资计提和现金流分类"],
            ["7 月结报税", "核对异常，执行结转和税费计提", "报表取数、税费测算、申报前校验"],
            ["8 导出备份", "导出 30 表，执行备份", "Excel 公式、政策依据、哈希校验和快照"],
        ],
        widths=[1.1, 2.3, 2.7],
    )

    doc.add_heading("1. 启动、登录与首次设置", level=1)
    step(
        doc, 1, "启动软件",
        "双击桌面“小企业会计智能记账报税工具”快捷方式，或在源码目录运行 python main.py。"
        "程序启动时加载常驻的 Qwen3.5 2B 本地模型，并检查 SQLite 和 v2 事件账本完整性。",
    )
    step(
        doc, 2, "创建或输入账户",
        "首次使用先创建本机账号和密码；以后每次启动先输入账号密码，验证通过后才加载账套和模型。"
        "右上角“修改密码”用于日后变更登录密码。",
    )
    step(
        doc, 3, "确认企业资料",
        "第一次进入账套时，填写企业名称、统一社会信用代码、经营行业和开账日期。"
        "保存后，企业名称同步到首页、报表 Excel 和后续税务底稿。",
    )
    step(
        doc, 4, "选择行业模板",
        "在一人公司工作台选择咨询与专业服务、软件与信息技术、电商与网络零售、"
        "内容创作与广告设计、本地维修与安装服务等模板。模板会带出常用科目和月末重点。",
    )

    doc.add_heading("2. 本月工作台", level=1)
    doc.add_paragraph(
        "“本月工作台”集中展示本月收入、费用、利润、增值税、所得税和五项开始工作的入口："
        "企业资料、票据流水、对账与月结、税费、导出。每张卡片都直接跳转到对应模块，"
        "适合每天打开软件先看今天要处理什么。"
    )
    add_picture(
        doc, SHOTS / "v2-dashboard.png",
        f"图 1  当前 {VERSION} 主窗口与本月工作台",
        6.55,
    )

    doc.add_heading("3. 批量导入票据、税务 Excel 和平台订单", level=1)
    step(
        doc, 1, "选择导入来源",
        "点击“票据批量导入”。可以把一张或多张图片、扫描 PDF、税务系统导出的"
        " .xls/.xlsx/.xlsm，以及抖音、B 站、淘宝等平台的订单导出 Excel 一起选中。",
    )
    step(
        doc, 2, "让程序全部自动识别",
        "文件加入后点击“全部识别并推荐”。进度条会显示读取、OCR、平台解析和科目推荐进度。"
        "大批量 Excel 在独立子进程解析，界面保持响应。",
    )
    step(
        doc, 3, "处理方向",
        "整批可以选择自动识别、进项或销项。单张票据也可以手动调整“进项/销项”和“借方/贷方”。"
        "平台成功订单默认按销项与平台待结算款进入复核，关闭和无效订单自动拦截。",
    )
    step(
        doc, 4, "统一复核和修改",
        "待复核列表支持单选、多选、全选、搜索和批量修改。双击一张票据可逐字段修改"
        "科目、日期、交易双方、金额、税额、摘要和方向；修改前后值写入只读操作日志。",
    )
    step(
        doc, 5, "统一确认入账",
        "核对无误后选择“入账选中”或“全部确认入账”。系统一次生成凭证、分录、"
        "v2 事件和发票台账，并自动刷新本月工作台、余额和报表。",
    )
    add_picture(
        doc, SHOTS / "v2-batch-import.png",
        f"图 2  {VERSION} 票据批量导入入口与流程提示",
        6.55,
    )

    doc.add_heading("4. 一句话记账与手工录入", level=1)
    doc.add_paragraph(
        "在“完整手工录入”中，可以用一句话写清“什么时候、和谁、发生了什么、金额多少、怎么结算”。"
        "例如：“2026年12月支付抖音推广费6200元，银行存款付款”。系统识别金额、日期、"
        "交易对象和现金流方向，再由本地 Qwen 模型推荐科目和借贷组合。"
    )
    step(
        doc, 1, "输入业务描述",
        "尽量包含日期、金额、对方、业务用途和收付方式。金额可以使用“元、万、1,200.50”等常见格式。",
    )
    step(
        doc, 2, "查看推荐与依据",
        "结果区会显示命中的词库层级、语义规则、模型推荐科目、推荐理由和借贷预览。"
        "对推荐不满意时可直接换科目或改用完整手工录入。",
    )
    step(
        doc, 3, "确认生成凭证",
        "只有点击确认后才会生成凭证和事件；软件先生成平衡分录，再把凭证、发票和业务摘要一起保存。",
    )
    add_picture(
        doc, SHOTS / "v2-manual-entry.png",
        "图 3  一句话记账与完整手工录入",
        6.55,
    )

    doc.add_heading("5. 事件中心：看得见每一分钱", level=1)
    doc.add_paragraph(
        "事件中心是 2.0 的核心入口。左侧按 17 组浏览 94 类事件；中间表单根据事件模板动态生成；"
        "右侧显示借方、贷方、金额尾差和完整追溯链。选择事件、填写参数、预览借贷腿，"
        "点击“过账”后生成事件、凭证、分录、分摊和余额。"
    )
    add_picture(
        doc,
        ASSETS / "readme-ledger-muse-gpt-image2.png",
        "图 4  事件、分摊、哈希链和自动备份的技术意象",
        4.15,
    )
    add_picture(
        doc, SHOTS / "v2-event-center.png",
        "图 5  2.0 事件中心实机界面：银行收款过账并刷新旧账套",
        6.55,
    )
    doc.add_heading("什么时候使用事件中心", level=2)
    add_table(
        doc,
        ["业务", "推荐事件", "结果"],
        [
            ["银行收款、付款", "BANK_RECEIPT / BANK_PAYMENT", "现金类科目与业务科目联动"],
            ["销售开票、未开票收入", "SALE_INVOICED / SALE_UNINVOICED", "收入、销项税、往来"],
            ["采购、费用与付款", "PURCHASE_INVOICED / EXPENSE / PURCHASE_PAYMENT", "成本费用、进项税、往来"],
            ["平台结算与佣金", "PLATFORM_SETTLEMENT / PLATFORM_FEE", "待结算、收入、平台费用"],
            ["工资、社保、个税", "PAYROLL_ACCRUAL / PAYROLL_PAYMENT / IIT_WITHHOLD", "薪酬、社保、个税"],
            ["固定资产与折旧", "FA_PURCHASE / FA_DEPRECIATION / FA_DISPOSAL", "资产、累计折旧、处置损益"],
            ["月末和年末", "PERIOD_CLOSE / YEAR_CLOSE", "损益结转、年度结转"],
        ],
        widths=[1.9, 2.85, 1.25],
    )

    doc.add_heading("6. 对账、期初、工资和固定资产", level=1)
    doc.add_paragraph(
        "“对账与资产”把基础账务集中在一个面板：期初余额、银行存款日记账、工资社保、固定资产。"
        "期初余额自动检查借方合计和贷方合计；银行流水导入后自动去重、匹配凭证和回填现金流项目；"
        "工资可一键生成工资凭证；固定资产按月生成折旧计划和一键折旧凭证。"
    )
    add_picture(
        doc, SHOTS / "v2-basic-accounting.png",
        "图 6  2.0 对账与资产面板",
        6.55,
    )

    doc.add_heading("7. 月结、税费计提和 30 表导出", level=1)
    doc.add_paragraph(
        "“月结与导出”是月末总控台。界面显示当前核算期间、本月收入、成本费用、利润、"
        "增值税测算、企业所得税、申报前检查、未开票收入、红字发票和印花税等项目。"
    )
    step(
        doc, 1, "刷新并执行账套检查",
        "点击“刷新”，再点击“执行账套检查”。程序会检查企业资料、期初、凭证、银行对账、"
        "工资社保、折旧、现金流分类、损益结转、税务资格和试算平衡。",
    )
    step(
        doc, 2, "生成税费计提",
        "在申报期末先确认增值税、附加税、企业所得税和印花税测算，再生成税费计提凭证。"
        "计提凭证进入总账并参与当月利润与报表。",
    )
    step(
        doc, 3, "结转损益",
        "点击“结转损益”，系统把收入、成本和费用结转到本年利润。结转可撤销，"
        "撤销前自动创建保护性备份。",
    )
    step(
        doc, 4, "导出财税 Excel",
        "点击“导出财税Excel”。工作簿包含 30 张工作表，从输入账套、总账和明细账，"
        "一直延伸到资产负债表、利润表、现金流量表、个税、印花税、企业所得税、"
        "年度汇算准备、申报校验和政策依据。",
    )
    add_picture(
        doc, SHOTS / "v2-tax-export.png",
        "图 7  2.0 月结与财税工作台",
        6.55,
    )

    doc.add_heading("8. 同步、政策包与云端更新", level=1)
    doc.add_paragraph(
        "“同步与政策”提供三种协作方式：在线同步中枢、U 盘迁移包和断网降级包。"
        "每台电脑按账套目录生成唯一设备号，事件按增量推送和拉取；同一事件发生载荷差异时，"
        "进入冲突队列，由人工选择本地、远端或忽略。"
    )
    step(
        doc, 1, "在线同步",
        "填写中枢 URL 和访问令牌，点击“中枢状态”“推送到中枢”或“从中枢拉取”。"
        "中枢默认运行在本机；局域网部署时使用令牌保护接口。",
    )
    step(
        doc, 2, "U 盘迁移",
        "没有网络时点击“一键迁出”生成 ZIP 包，在另一台电脑点击“一键迁回”。"
        "迁移包含 manifest、事件、快照、政策包和文件哈希。",
    )
    step(
        doc, 3, "政策候选",
        "把政策原文粘贴到政策区，生成候选包。校验器检查文号、日期、有效期、税率和字段类型；"
        "人工确认后才生效，可回滚和回放。",
    )
    add_picture(
        doc, SHOTS / "v2-sync-policy.png",
        "图 8  2.0 同步、迁移和政策包面板",
        6.55,
    )
    doc.add_heading("4. 云端更新中心", level=2)
    doc.add_paragraph(
        "“云端更新”连接任意兼容 OpenAI Chat Completions 的 API。顶部填写 API 地址、"
        "模型和 API Key，点击“连接检查”。云端只生成候选，本机先校验文号、日期、"
        "税率、官方来源、科目和词条冲突，再由用户确认、驳回或回滚。"
    )
    step(
        doc, 1, "选择更新类型",
        "可在“政策规则”“法律法规”“语义词条”之间选择。政策规则更新税率、阈值和申报频率；"
        "法律法规更新权威依据表；语义词条补充书面同义词和口语表达。"
    )
    step(
        doc, 2, "上传文件或输入原文",
        "点击“上传官方原文文件”选择 TXT、Markdown、PDF、DOCX、XLSX、CSV、JSON 或 XML。"
        "文件在本机提取文字并显示 SHA-256，确认内容后可继续修改，再点击“请求云端生成建议”。"
    )
    step(
        doc, 3, "检查差异和证据",
        "右侧候选列表保留 PENDING、APPLIED、REJECTED、ROLLED_BACK 状态。"
        "选中候选后，中间区域展示变化前后、规则或词条差异、官方 URL 和模型名称。"
    )
    step(
        doc, 4, "确认、驳回或回滚",
        "“确认应用”才写入政策规则、法律依据或词库；“驳回”要求填写原因；"
        "已应用候选可以回滚。所有动作写入独立哈希审计链，语义词条确认后立即热加载。"
    )
    add_picture(
        doc, SHOTS / "v2-cloud-update.png",
        "图 9  云端更新中心：文件上传、文字输入、候选确认与回滚",
        6.55,
    )

    doc.add_heading("9. 操作日志、备份与恢复", level=1)
    doc.add_paragraph(
        "操作日志使用只读视图。登录、票据修改、批量复核、入账、备份、反过账和退出都写入审计链，"
        "并记录修改前后值。新日志包含事件编号、操作人、时间和 SHA-256 哈希链；"
        "日志文件可导出留档，软件内不提供改写入口。"
    )
    add_picture(
        doc, SHOTS / "v2-audit-log.png",
        "图 10  2.0 只读操作日志",
        6.55,
    )
    doc.add_heading("自动备份", level=2)
    doc.add_paragraph(
        "每次启动时，程序先检查 SQLite 完整性，再把 accounting.db、v2_ledger.db、"
        "JSON 兼容镜像和 manifest 写入压缩备份。最近 5 份启动备份自动保留。"
        "“存档管理”可手动备份、校验、导入、导出和恢复；恢复前会再次备份当前状态。"
    )
    add_table(
        doc,
        ["备份内容", "作用"],
        [
            ["accounting.db", "旧界面 SQLite 读模型和兼容数据"],
            ["v2_ledger.db", "不可变事件、凭证、分录、余额、规则和政策包"],
            ["JSON 镜像", "可读数据副本与故障修复"],
            ["manifest.json", "文件 SHA-256、版本和账套方向"],
        ],
        widths=[1.7, 4.3],
    )

    doc.add_heading("10. 30 张导出表怎么用", level=1)
    add_table(
        doc,
        ["工作表组", "内容", "使用建议"],
        [
            ["账务底稿", "月度总览、凭证、总账、明细账、日记账、余额表", "核对每笔业务和科目余额"],
            ["财务报表", "资产负债表、利润表、现金流量表", "查看经营结果并继续微调"],
            ["票据与银行", "发票台账、银行对账、现金流分类", "核对收入、进项、流水和待结算"],
            ["工资资产", "工资社保、固定资产、折旧明细", "核对薪酬成本和折旧"],
            ["税务准备", "增值税、个税、印花税、所得税预缴、年度汇算准备", "形成申报工作底稿"],
            ["治理", "政策依据、纳税调整、申报校验、使用说明", "保留口径、复核证据和版本信息"],
        ],
        widths=[1.35, 2.8, 1.85],
    )

    doc.add_heading("11. 月度全周期检查清单", level=1)
    checklist = [
        "第一步确认企业资料、开账日期和期初借贷平衡。",
        "本月票据、PDF、税务 Excel 和平台订单全部导入并完成复核。",
        "银行流水完成对账，现金流项目分类完成。",
        "工资社保、固定资产折旧、无形资产摊销和待摊费用已处理。",
        "红字发票、未开票收入、其他应收应付和平台结算已核对。",
        "增值税、附加税、企业所得税、个税和印花税测算完成。",
        "税费计提凭证和损益结转已完成，试算平衡无异常。",
        "申报前校验通过，30 张 Excel 底稿已导出。",
        "手动备份一份，并把备份复制到另一块硬盘或可信存储。",
        "归档本月，锁定历史数据；下月从新期间继续录入。",
    ]
    for index, item in enumerate(checklist, start=1):
        paragraph = doc.add_paragraph(style="List Number")
        paragraph.add_run(item)

    doc.add_heading("12. 常见问题直接处理", level=1)
    add_table(
        doc,
        ["看到的情况", "处理方法"],
        [
            ["金额框是 0.00", "直接输入真实业务金额；提交前会提示“金额必须大于0”"],
            ["一张票据推荐科目不准确", "双击该行修改科目；多张同业务票据可多选后批量修改"],
            ["一张票识别成买入", "在复核区把票据方向改为“销项”或手动选择“进项/销项”"],
            ["平台订单没有立刻出现", "确认是交易成功订单；关闭、未支付和无效订单会被自动拦截"],
            ["模型暂时没有就绪", "继续使用明确词库规则；模型恢复后可点“重新匹配”"],
            ["某个月已归档", "通过归档确认流程重新打开月份；操作前会自动备份"],
            ["同一条业务两台电脑数据不同", "拉取同步后进入冲突队列，选本地、远端或忽略"],
            ["备份能不能恢复", "在存档管理选择备份并校验；恢复前会再次保存当前账套"],
        ],
        widths=[2.0, 4.0],
    )

    doc.add_heading("13. 升级和迁移到 2.0", level=1)
    doc.add_paragraph(
        "2.0 保留旧账套数据目录，并在启动时创建 v2_ledger.db。"
        "旧界面继续可用，所有旧凭证会迁移为事件，后续旧界面录入会自动形成 v2 事件，"
        "事件中心操作也会刷新旧界面的余额和报表。"
    )
    doc.add_paragraph(
        "命令行升级前可以先单独运行备份：python tools/upgrade.py <旧账套目录>。"
        "升级器会生成独立备份、迁移事件、播种税规则、校验 schema、不变量、"
        "事件数量、借贷平衡和追溯链。重复执行不会新增重复分录。"
    )

    doc.add_heading("14. 技术扩展入口", level=1)
    add_picture(
        doc,
        ASSETS / "readme-developer-gpt-image2.png",
        "图 11  开发者工作台与事件图",
        5.55,
    )
    doc.add_paragraph(
        "开发者可以从 events.py 增加事件模板，从 event_entry.py 获取自动表单，"
        "从 ledger.py 使用整数分与事件哈希链，从 v2_projection.py 生成旧界面的读模型，"
        "从 finance_exporter.py 输出报表，从 sync_pack.py / sync_server.py 增加协作能力。"
    )
    add_table(
        doc,
        ["扩展目标", "入口文件", "基本步骤"],
        [
            ["新增一种业务事件", "events.py / event_types_builtin.json", "定义参数、科目腿、借贷表达式、测试"],
            ["新增词库语义", "vocab_library_small_enterprise.json", "增加词语、层级、逻辑说明和回归语料"],
            ["新增税政策", "policy_pack.py / policy_cloud.py", "形成候选包、确认、应用、回滚"],
            ["新增报表", "v2_projection.py / finance_exporter.py", "增加取数、公式、黄金快照"],
            ["新增同步策略", "sync_pack.py / sync_server.py", "增加事件合并、冲突类型和认证"],
        ],
        widths=[1.55, 2.3, 2.15],
    )

    ending = doc.add_paragraph()
    ending.paragraph_format.space_before = Pt(8)
    lead = ending.add_run("完成后的结果：")
    lead.bold = True
    lead.font.color.rgb = RGBColor.from_string(CSS_TEAL[1:])
    ending.add_run(
        "按照本说明书完整走一遍，你会得到一套可追溯的事件账本、一份借贷平衡的总账、"
        "一套公式联动的 30 表 Excel 底稿、一份带政策依据和审计痕迹的月度工作记录，"
        "以及可恢复、可同步、可继续扩展的本地财税数据资产。"
    )

    output.parent.mkdir(parents=True, exist_ok=True)
    doc.save(output)
    return output


def main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--output",
        type=Path,
        default=REPO / "docs" / "小企业会计智能记账报税工具-全周期使用教程-v2.0.2.docx",
    )
    args = parser.parse_args()
    print(build_manual(args.output))


if __name__ == "__main__":
    main()
