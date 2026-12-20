<p align="center">
  <img src="docs/assets/readme-hero-gpt-image2.png" alt="小企业会计智能记账报税工具 · Event Ledger" width="100%">
</p>

<h1 align="center">小企业会计智能记账报税工具</h1>

<p align="center"><strong>把票据、银行流水、平台订单和一句人话，直接变成可追溯的会计事件流、凭证、报表与报税准备底稿。</strong></p>

<p align="center">
  <a href="#它能做什么"><img alt="Version" src="https://img.shields.io/badge/version-2.0.2-173B57"></a>
  <a href="#事件账本引擎"><img alt="Event Types" src="https://img.shields.io/badge/events-94-21A68A"></a>
  <a href="#完整科目体系"><img alt="Accounts" src="https://img.shields.io/badge/accounts-66-225A8C"></a>
  <a href="#一次导出一套完整底稿"><img alt="Excel" src="https://img.shields.io/badge/excel-30%20sheets-E59A2F"></a>
  <a href="#工程质量"><img alt="Tests" src="https://img.shields.io/badge/tests-1043-2F855A"></a>
  <a href="LICENSE"><img alt="License" src="https://img.shields.io/badge/license-Apache--2.0-E06D2B"></a>
  <a href="https://github.com/superalp1985/small-enterprise-accounting-assistant/releases/tag/v2.0.2"><img alt="Release" src="https://img.shields.io/badge/release-v2.0.2-8B5CF6"></a>
</p>

<p align="center">
  <a href="docs/小企业会计智能记账报税工具-全周期使用教程-v2.0.2.docx">全周期使用说明书</a>
  ·
  <a href="docs/reports/小企业会计智能记账报税工具-2.0.2-本地自审与实测报告.docx">2.0.2 本地自审与实测报告</a>
  ·
  <a href="#下载-v202">下载 v2.0.2</a>
  ·
  <a href="#快速开始">快速开始</a>
  ·
  <a href="#继续开发">继续开发</a>
</p>

---

## 下载 v2.0.2

**[GitHub Release v2.0.2](https://github.com/superalp1985/small-enterprise-accounting-assistant/releases/tag/v2.0.2)**

| 文件 | 用途 |
| --- | --- |
| [Windows 完整安装包](https://github.com/superalp1985/small-enterprise-accounting-assistant/releases/download/v2.0.2/SmallEnterpriseAccounting-Setup-2.0.2.exe) | 全新安装；内置 Qwen 模型、OCR 和 Python 运行环境 |
| [2.0.1 → 2.0.2 更新补丁](https://github.com/superalp1985/small-enterprise-accounting-assistant/releases/download/v2.0.2/SmallEnterpriseAccounting-Update-2.0.1-to-2.0.2.exe) | 已安装 2.0.1 时直接升级 |
| [补丁 ZIP](https://github.com/superalp1985/small-enterprise-accounting-assistant/releases/download/v2.0.2/SmallEnterpriseAccounting-Update-2.0.1-to-2.0.2.zip) | 补丁安装器、SHA-256 与升级说明打包下载 |
| [2.0.2 本地自审与实测报告](https://github.com/superalp1985/small-enterprise-accounting-assistant/releases/download/v2.0.2/SmallEnterpriseAccounting-2.0.2-Audit-Report.docx) | 1,043 项测试、M7/M8 门禁、真实模型、实机验收与 5 万事件压力结果 |
| [全周期使用教程](https://github.com/superalp1985/small-enterprise-accounting-assistant/releases/download/v2.0.2/SmallEnterpriseAccounting-2.0.2-User-Manual.docx) | 从建账、票据导入、复核入账到月末结账、报税准备和 30 表导出 |

主安装包 SHA-256：`D141AF681EFD70B996EA1CB479B0486DEB5F040D4C608D3D0936123C86D4C628`

更新补丁 SHA-256：`A8917EC2F25B770CEC4B9B992604A208CDC7508BD888FF53E9AA8D75CE06C2A2`

---

## 这不是一张报税模板

它是一台装在本机里的“一人公司财税工作站”。

传统工具把用户挡在会计科目、借贷方向、现金流量项目和凭证结构前面。这个项目换了一条路：

- 票据 OCR、税务 Excel、平台订单、银行流水和自然语言，统一进入识别管线。
- 三层语义词库、四层词库 v2 和本地 Qwen 模型，把口语业务映射到正确科目。
- 94 类内置事件和三层兜底，把一笔业务变成可校验、可追溯、可重放的事件。
- 事件派生凭证、分录、余额、现金流量、报表和 30 张 Excel 工作底稿。
- 每一分钱都能从报表单元格追溯到凭证腿、事件、分摊和原始单据。
- SQLite WAL、启动完整性检查、自动备份、恢复校验和不可变事件约束，把数据安全做成系统能力。
- 多设备同步、U 盘迁移包、冲突裁决和版本化政策包，让本地工具也能形成团队工作流。
- 联网更新中心可以上传政策/法规文件或直接输入原文，通过云端 API 生成政策、法律依据和语义词条建议；本机强校验、用户确认后才生效，支持驳回、回滚和审计。

面向一人公司，它把“不会记账、不想学 ERP、请不起专职会计”的日常运行成本压到最低；面向开发者，它是一套清晰、模块化、可扩展的本地优先财税引擎。

## 它能做什么

| 工作场景 | 工具能力 |
| --- | --- |
| 纸质票、电子票、PDF 和截图 | RapidOCR 图片/PDF 识别，支持新版数电票字段分离、多行商品、20 位发票号码和重复票拦截 |
| 税务系统批量导出 | 直接读取 `.xls`、`.xlsx`、`.xlsm`，批量识别、自动推荐科目、人工复核后统一入账 |
| 抖音、B 站、淘宝等平台订单 | 读取平台订单导出 Excel，识别交易成功、关闭、退款、佣金、激励、结算和待结算资金流 |
| 日常记账 | 一句话提取金额、日期、结算方式、业务对象与科目，本地模型给出分类和推荐理由 |
| 批量票据处理 | 多选、全选待复核、批量修改科目/方向/摘要/交易双方、双击单票纠错、批量入账 |
| 进项与销项 | 票据方向和借贷方向分离，支持普通票、专票、红字发票、未开票收入与价税分离 |
| 科目与行业模板 | 完整 66 科目主档，内置咨询、软件、电商、内容创作、维修安装、商贸、制造、建筑、农林等行业模板 |
| 月末处理 | 工资、社保、固定资产折旧、银行对账、现金流分类、税费计提、损益结转、归档与反过账 |
| 税务准备 | 小规模纳税人增值税、小型微利企业所得税、个人所得税、印花税、年度汇算准备和申报前校验 |
| 财务报表 | 资产负债表、利润表、现金流量表、总账、明细账、日记账、科目余额表、发票台账和税务底稿 |
| Excel 交付 | 一次导出 30 张工作表，公式联动、勾稽检查、逐分追溯，拿到即可继续整理、调整和留档 |
| 数据安全 | SQLite WAL、`integrity_check`、事件哈希链、自动备份、备份篡改检测、恢复前不变量校验 |
| 多设备协同 | 同步中枢、增量迁移包、U 盘离线包、事件并集合并、冲突人工裁决和 Bearer 令牌 |
| 政策维护 | 政策依据版本化、规则生效/失效日期、候选包人工确认、回滚和审计哈希链 |
| 云端更新 | 上传 TXT/PDF/DOCX/XLSX 或输入原文，云端生成政策规则、法律法规、词条建议，用户确认后原子更新 |
| 操作审计 | 记录登录、修改前后值、批量复核、入账、备份和退出，日志只读查询与导出 |

## 从输入到 30 张表

```mermaid
flowchart LR
    A[票据图片 / PDF] --> OCR[RapidOCR + 文本层解析]
    B[税务 Excel] --> XLS[批量识别与去重]
    C[平台订单] --> XLS
    D[银行流水] --> REC[对账与现金流分类]
    E[一句话] --> AI[词库 + Qwen3.5 2B]
    OCR --> REVIEW[统一复核台]
    XLS --> REVIEW
    REVIEW --> EVENT[94 类事件引擎]
    REC --> EVENT
    AI --> EVENT
    EVENT --> CHAIN[不可变事件哈希链]
    CHAIN --> POST[凭证 / 分录 / 分摊]
    POST --> BAL[余额 / 总账 / 明细账]
    BAL --> REPORT[资产负债表 / 利润表 / 现金流量表]
    BAL --> TAX[增值税 / 所得税 / 个税 / 印花税]
    REPORT --> XLSX[30 张 Excel 工作底稿]
    TAX --> XLSX
```

<table>
<tr>
<td width="38%" valign="top">
<img src="docs/assets/readme-ledger-muse-gpt-image2.png" alt="Event Ledger">
</td>
<td width="62%" valign="top">

## 事件账本引擎

**事件是真相，凭证和报表都是派生物。**

- 94 类内置事件覆盖采购、销售、费用、往来、工资、固定资产、存货、税费、借款、平台结算和期末结转。
- 自定义事件、调整、冲销三层兜底，让特殊业务也能进入同一条审计链。
- 金额全部使用整数分；每次量化产生 `RoundingEvent`，尾差进入差异队列。
- 事件使用 `(device_id, seq)` 排序、`prev_hash → hash` 组成哈希链，数据库触发器阻止内容被改写。
- 任意余额可下钻到事件、凭证腿、分摊、原始单据；任意报表数字都能回到一分钱。
- 旧界面修改已过账凭证时追加 `ADJUSTMENT` 事件，历史记录继续留痕。

**关键词：**`append-only` · `hash-chain` · `immutable event` · `exact minor units` · `replayable projection`

</td>
</tr>
</table>

## 完整科目体系

<p align="center">
  <img src="assets/finance-app-icon.png" alt="66 accounts" width="140">
</p>

项目内置独立的《小企业会计准则》66 科目主档。科目负责会计核算，词库只负责自然语言到科目的语义映射，两者职责分离。

```text
资产类  1xxx  ── 现金、银行、往来、存货、固定资产、无形资产
负债类  2xxx  ── 应付、预收、薪酬、税费、借款、长期负债
权益类  3xxx  ── 实收资本、资本公积、盈余公积、未分配利润
成本类  4xxx  ── 研发支出、工程施工、机械作业
损益类  5xxx  ── 收入、成本、税金、销售、管理、财务、营业外收支
```

行业模板不是简单换几个按钮，而是把常见业务、推荐科目、月末重点和风险提示一起带入工作台。

## 语义对齐与本地模型

### 语义路由

- L1 330 / L2 5,212 / L3 17,341 的四层词库、完整 66 科目目录、250 个语义类别、6,252 条精确标签索引和 109 条消歧规则。
- 2,593 条固定回归语料（严格 2,507 + 独立歧义/负面契约 86），逐科目覆盖 66/66。
- 明确词走确定性规则，口语、冲突词和复杂业务交给本地模型。
- 每个模型推荐都带规则词库分类、规则依据、推荐科目和自然语言理由。

### 本地推理

- Qwen3.5 2B Q4 常驻内存。
- GPU 优先、CPU offload 回退、12K 上下文、思考模式关闭、候选分类按预算筛选。
- llama.cpp 本地服务，无需把业务文本发送到云端。
- RapidOCR + PDF 文本层双路径：电子票优先提取文本层，扫描票走 OCR。

## 云端更新：建议、确认、应用、回滚

联网版不是“云端直接改账”。它把模型放在建议层，把最终生效权留在用户手中：

```mermaid
sequenceDiagram
    actor User as 用户
    participant GUI as 云端更新中心
    participant Local as 本地校验与审计
    participant API as 云端 API
    participant Data as 规则 / 法律依据 / 词库
    User->>GUI: 上传官方文件或输入政策原文
    GUI->>API: 发送已确认文本与当前记录摘要
    API-->>GUI: 政策包 / 法律依据 / 词条建议 JSON
    GUI->>Local: 校验文号、日期、税率、.gov.cn URL、科目和词条冲突
    Local-->>User: 展示差异预览与证据
    User->>GUI: 点击确认应用
    GUI->>Data: 原子更新并写入哈希审计链
    User->>GUI: 需要时点击回滚
    GUI->>Data: 恢复应用前快照
```

<p align="center">
  <img src="docs/assets/manual/v2-cloud-update.png" alt="云端更新中心" width="88%">
</p>

- **政策规则**：确认后写入版本化政策包和 `rules`，同步更新本机税率、阈值与申报频率。
- **法律法规**：确认后写入 `legal_references`，自动进入报表“政策依据”工作表。
- **语义词条**：确认后原子写回词库 JSON，并立即热加载到语义匹配器。
- **文件上传**：TXT、Markdown、PDF、DOCX、XLSX、CSV、JSON、XML 先在本地提取正文；上传前可以继续编辑。
- **安全闭环**：PENDING → APPLIED / REJECTED → ROLLED_BACK，每次动作都有哈希审计记录。

## 工程质量

<p align="center">
  <img src="docs/assets/readme-developer-gpt-image2.png" alt="Developer Experience" width="100%">
</p>

| 指标 | 当前结果 |
| --- | ---: |
| 自动化测试 | 1,043 项 |
| 自动化通过 | 1,043 项 |
| 自动化跳过 | 0 项 |
| 真实业务实机验收 | 9 / 9 阶段通过 |
| M8 发布门禁 | 15 / 15 |
| 非 GUI 分支覆盖率 | 86.12% |
| v2 模块扩围覆盖率 | 90.06% |
| 真实平台订单 | 1,592 行；1,271 可入账；321 拦截 |
| 真实税务导出 | 5,827 张 XLS 基础发票（6,783 行商品明细仅作汇总）+ 1,613 张 XLSX，稳定子进程解析、不重复计票 |
| 事件账本 | 1,508 事件 / 3,042 分录 / 0 违例 / 试算差额 0.00 |
| 30 表全周期 | 66 科目、12 个月、公式错误 0 |
| 黄金快照 | v1 → v2 → v1′ → 30 张表全部纳入比较，零差异 |

完整修复清单、本地源码自审、模型评测与压力测试结果见：[2.0.2 本地自审与实测报告](docs/reports/小企业会计智能记账报税工具-2.0.2-本地自审与实测报告.docx)；真实业务实机验收见：[2.0.1 真实业务实机验收报告](docs/reports/小企业会计智能记账报税工具-2.0.1-真实业务实机验收报告.docx)。

## 技术栈

<table>
<tr>
<th>层</th>
<th>实现</th>
</tr>
<tr><td>桌面界面</td><td>Tkinter / ttk，纯本地 Windows 桌面应用</td></tr>
<tr><td>事件存储</td><td>SQLite WAL、append-only event、hash chain、triggers</td></tr>
<tr><td>会计内核</td><td>94 类事件模板、66 科目、整数分、分摊守恒、版本化规则</td></tr>
<tr><td>语义引擎</td><td>四层词库、消歧规则、评测语料、Qwen3.5 2B Q4</td></tr>
<tr><td>OCR</td><td>RapidOCR、PDF 文本层、税务 Excel `.xls/.xlsx/.xlsm`</td></tr>
<tr><td>模型服务</td><td>llama.cpp、GPU 优先、CPU offload、常驻 12K 上下文、候选分类预算裁剪</td></tr>
<tr><td>报表</td><td>30 表工作簿、公式联动、黄金快照、逐分追溯</td></tr>
<tr><td>同步</td><td>HTTP 同步中枢、事件并集、冲突队列、Bearer Token</td></tr>
<tr><td>云端更新</td><td>OpenAI 兼容聊天 API、文件正文提取、强校验、候选确认、回滚审计</td></tr>
<tr><td>离散计算</td><td>整数分与精确分摊，量化残差显式入库</td></tr>
<tr><td>打包</td><td>PyInstaller + Inno Setup，本地模型与 OCR 运行时离线分发</td></tr>
</table>

## 一次导出一套完整底稿

导出的 Excel 不是孤立的几张统计表，而是一套互相勾稽的财税工作簿：

- 月度总览、使用说明、科目目录、期初余额、记账凭证
- 总分类账、明细分类账、现金银行日记账、发票台账、银行对账
- 工资社保、固定资产、折旧明细、科目余额表、报表取数底稿
- 会小企01资产负债表、会小企02利润表、会小企03现金流量表
- 增值税测算、个税测算、印花税准备、所得税预缴、年度汇算准备
- 申报校验、政策依据、纳税调整、税务期间

报表中的数字可以回到事件账本，事件可以回到凭证腿，凭证腿可以回到发票、订单、银行流水或原始附件。

## 谁最适合

| 用户 | 使用方式 |
| --- | --- |
| 一人公司经营者 | 自己识别票据、月度记账、对账、结账和准备报税资料 |
| 电商与内容创作者 | 导入平台订单、佣金、投流、退款、结算和经营费用 |
| 自由职业者与服务业个体户 | 用一句话记录收入、费用、借款、报销和往来 |
| 小微企业老板 | 查看真实经营数据，导出可继续整理的财务和税务底稿 |
| 代理记账从业者 | 批量导入、语义推荐、统一复核、操作日志和多账套工作 |
| Python 开发者 | 扩展事件模板、行业规则、OCR 管线、同步服务和报表 |
| 财税产品团队 | 复用本地事件内核、政策包、审计链和离线交付体系 |

## 面向开发者

项目按职责拆成可独立测试的模块：

```text
money.py                 整数分、比率、量化与舍入事件
ledger.py                事件、凭证、分录、分摊、余额、哈希链
events.py                94 类事件模板与渲染引擎
event_entry.py           动态表单模型、预览、提交与差异队列
ledger_bridge.py         v1 工作流与 v2 事件账本运行时双向桥接
v2_projection.py         v2 事件投影为 30 表读模型
reporting.py             报表与一分钱追溯
sync_pack.py             迁移包、增量包、事件并集、冲突处理
sync_server.py           同步中枢与客户端
policy_pack.py           政策包、确认、回滚、回放与审计
policy_cloud.py          政策原文 → 候选包
cloud_updates.py         政策/法律/词条云端候选、确认、应用、回滚
migrate_v1_v2.py         v1 账套无损迁移
modules/                 桌面业务模块
schema/                  SQLite schema 与完整性触发器
tests/                   1,043 项自动化测试
tools/                   黄金快照、性能基线、里程碑门禁
scripts/                 压力审计、报告生成、事件目录与词库生成
```

开发原则：

1. 金额只在输入处转换为整数分，核心计算拒绝 float。
2. 已过账事件只追加冲销、调整或修正事件。
3. 每条业务规则都有版本、生效日期和可回放依据。
4. 新功能先补失败测试，再实现，再进入 M8 门禁。
5. 报表功能必须通过 v1/v2 投影往返和黄金快照。

## 快速开始

### 普通用户

下载 [Windows 完整安装包 v2.0.2](https://github.com/superalp1985/small-enterprise-accounting-assistant/releases/download/v2.0.2/SmallEnterpriseAccounting-Setup-2.0.2.exe)，双击安装。安装包内置 Qwen 模型、GPU/CPU 推理组件、RapidOCR 和精简 Python 运行时。

### 源码运行

```powershell
git clone https://github.com/superalp1985/small-enterprise-accounting-assistant.git
cd small-enterprise-accounting-assistant
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python main.py
```

### 验证与实机验收

```powershell
pip install -r requirements-dev.txt
python -m unittest discover -s tests -v
python scripts/run_real_acceptance.py --version 2.0.2 --json build/real-acceptance.json
python scripts/run_stress_audit.py --events 10000 --json build/stress-audit.json
python tools/perf_baseline.py --events 10000 --out build/perf-10000.json
python tools/verify_m8.py
```

### 配置云端更新 API

在“云端更新”页面填写 API 地址、模型和 API Key，也可以提前设置环境变量：

```powershell
$env:ACCOUNTINGDEMO_CLOUD_BASE_URL = "https://your-endpoint.example/v1"
$env:ACCOUNTINGDEMO_CLOUD_MODEL = "your-model"
$env:ACCOUNTINGDEMO_CLOUD_API_KEY = "your-secret"
```

API Key 只保存在当前进程环境中，不写入账套、报告、日志或 Git。

### 生成 Windows 离线包

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\build_windows_release.ps1
```

构建脚本会运行资源冒烟测试、全周期 66 科目验收、30 表黄金快照，再由 Inno Setup 生成安装程序。

## 继续开发

这个项目的架构为后续开发留出了清晰的扩展面：

| 方向 | 扩展点 |
| --- | --- |
| 新行业模板 | 增加行业事件卡片、科目启用集、月度清单和语义评测集 |
| 新票据格式 | 在 OCR 适配层增加版式解析器，继续复用统一复核与事件链 |
| 新平台资金活动 | 增加平台导出映射、净额拆分规则和固定回归语料 |
| 新政策 | 新增政策包 JSON，经人工确认后自动写入 `rules` 与审计链 |
| 新报表 | 扩展投影与公式取数，黄金快照保证旧报表零回归 |
| 新桌面能力 | 以事件账本为后端增加预算、合同、库存或经营看板 |
| 多组织协同 | 扩展租户、账套、角色和设备策略，复用同步中枢与冲突队列 |
| 插件生态 | 事件模板、行业包、政策包、报表包均可做成版本化插件 |
| 税务连接器 | 将申报前校验结果接入授权数据接口或企业内网服务 |
| 多端应用 | v2 事件账本与投影层可直接支撑 Web、移动端或服务端应用 |

推荐开发流程：

```text
定义事件/政策 -> 写失败测试 -> 实现规则 -> v1/v2 往返 -> 黄金快照
-> 全周期验收 -> 压力测试 -> M8 门禁 -> 打包含模型
```

## 项目文档

- [全周期使用说明书 v2.0.2](docs/小企业会计智能记账报税工具-全周期使用教程-v2.0.2.docx)
- [2.0.2 本地自审与实测报告](docs/reports/小企业会计智能记账报税工具-2.0.2-本地自审与实测报告.docx)
- [2.0.1 真实业务实机验收报告](docs/reports/小企业会计智能记账报税工具-2.0.1-真实业务实机验收报告.docx)
- [2.0 实施计划](docs/v2/00-实施计划.md)
- [事件数据模型](docs/v2/01-数据模型.md)
- [金额与舍入](docs/v2/02-金额与舍入.md)
- [事件与分摊](docs/v2/03-事件与分摊.md)
- [追溯规范](docs/v2/04-追溯.md)
- [政策包规范](docs/v2/05-政策包规范.md)
- [迁移包与同步](docs/v2/06-迁移包与同步.md)
- [词库规范](docs/v2/07-词库规范.md)
- [测试与验收](docs/v2/08-测试与验收.md)
- [事件类型全集](docs/v2/09-事件类型全集.md)
- [Windows 打包与测试](docs/v2/11-Windows打包与测试.md)
- [云端更新中心设计](docs/云端更新中心.md)

## 开源许可

本项目采用 **Apache License 2.0**：

- 可使用、修改、分发、嵌入商业产品与提供托管服务；
- 允许二次开发和私有业务集成；
- 按 Apache 2.0 第 3 条提供与贡献不可分割的专利许可；
- 1.7.7 及更早版本继续按当时许可使用。

详见 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)。

## 特别鸣谢

特别感谢微信好友 **子非鱼** 对 v2.0.1 进行完整实机评测并提交实机故障与文档审计反馈，直接推动 2.0.2 在账务正确性、复核防呆、模型链路、词库门禁和测试口径上的系统修复。

特别感谢 **A~御福茶坊**（经营八马、华祥苑等）参与真实票据、平台订单和日常记账流程测试反馈。

---

<p align="center">
  <strong>让每一个一人公司，都拥有一套自己的本地财税引擎。</strong>
</p>

<p align="center">

</p>
