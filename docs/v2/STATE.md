# v2.0 进度（STATE）

> 本文件是断点续做文件。换模型、中断、开新对话时先读它。
> 规则：只改「当前」和「下一步」，完成一项打勾一项。

## 里程碑总览

| 里程碑 | 内容 | 状态 |
| --- | --- | --- |
| M0 | 规范 01–08 + 基线 + 黄金快照 | ✅ 完成（4/4 PASS） |
| M1 | 数据层 v2（整数分 / 新 schema / 迁移 / 哈希链） | ✅ 完成（6/6 PASS） |
| M2 | 事件中心 + 强追溯（94 类 + 自定义） | ✅ 完成（7/7 PASS） |
| M3 | 报表与税务（30 表改接 + 三税规则化 + 事件中心） | ✅ `3b13fd9`+界面提交 |
| M4 | 政策包（候选 → 人工确认 → 签名生效/回滚） | ✅ |
| M5 | 迁移包与离线工作流（双向合并） | ✅ |
| M6 | 在线同步 + 云端政策候选 | ✅ 完成（14/14 PASS） |
| M7 | 词库 v2 四层扩充 | ✅ 完成（16/16 PASS） |
| M8 | 2.0.0 打包（Windows 由王先生做） | ✅ 完成（15/15 PASS） |

## M0 步骤

- [x] M0.1 测试环境 `.venv`（numpy/pandas/openpyxl/xlrd/requests）→ `~/ai/accounting-erp/.venv`
- [x] M0.2 基线测试：`unittest discover -s tests` → **80 用例 OK（skipped 2），11.2 s**
- [x] M0.3 全周期验收 ok=True（12 月 / 66 科目 / 30 表），黄金快照 650 KiB，重跑 0 差异
- [x] M0.4 规范 01–08 全部落盘（另含 09 事件全集 + STATE）
- [x] M0.5 `tools/golden.py`、`tools/verify_m0.py`、`docs/reports/M0-规范与基线.md`
- [x] M0.6 本地提交

## M1 步骤（已完成）

- [x] M1.1 `money.py`：Money / Rate / RoundingEvent / tax_split / allocate（最大余数法）
- [x] M1.2 `schema/m01_v2.sql` + `ledger.py`（14 表、哈希链、余额重算、追溯 API、事件类型注册表）
- [x] M1.3 float 守卫（`FloatAmountError`）
- [x] M1.4 `migrate_v1_v2.py`（期初事件、来源映射、发票 documents、迁移日志）
- [x] M1.5 `rebuild_balances()` 幂等 + 与 postings 零差异
- [x] M1.6 测试 **172 用例全绿**（新增 92：money 48 / ledger 29 / migration 15）
- [x] M1.7 黄金快照 0 差异；全周期账套迁移 310 行 → 312 分录，0 违例
- [x] M1.8 `tools/verify_m1.py`（6/6 PASS）+ `docs/reports/M1-数据层.md` + 本地提交

## M2 步骤（已完成）

- [x] M2.1 `scripts/event_specs.py`：94 类机器模板（参数表 + 腿表达式 + 可涉及科目）
- [x] M2.2 `gen_event_catalog.py` 合并校验 → `event_types_builtin.json` 的 `template` 键（与 09 文档同源）
- [x] M2.3 `events.py`：渲染 / 过账 / 分摊 / 凭证 / 分录 / 平衡腿倒挤 / alt 翻科目
- [x] M2.4 动态事件：期初建账、结转损益、年度结转、调账、冲销、自定义
- [x] M2.5 差异队列 `schema/m02_differences.sql` + `add/resolve/open_differences`
- [x] M2.6 追溯：`voucher_of` / `trace_legs`（事件 → 分摊 → 分录 → 凭证）
- [x] M2.7 自定义事件注册 + 持久化 + 重载（与内置同权同校验）
- [x] M2.8 测试 **393 用例全绿**（新增 221：静态正负 176 + 引擎 29 + 覆盖 16）
- [x] M2.9 `tools/verify_m2.py`（7/7 PASS）+ `docs/reports/M2-事件与追溯.md` + 本地提交

## M3 步骤（进行中：账已接好，界面待做）

- [x] M3.1 报表层接 v2 账本：`v2_projection.py` 投影桥（v2 → v1 文档）+
      `schema/m03_posting_label.sql`（`subject_label` / `origin_id` 保真字段）；
      实测 **v1 → v2 → v1' → 30 表与黄金快照 0 差异**
- [x] M3.2 取数追溯层：`reporting.py`（`ReportTracer`：account_trace / trace_rows /
      trace_event / one_cent_trace + `export_trace_workbook` 两张表）+
      `tools/_m3_trace_check.py`（312 条分录 100% 可追溯，159 个科目×期间余额自洽）
- [x] M3.3 三税规则化：`tax_rules.py`（`rules` 表版本化、候选 PENDING → 人工确认 ACTIVE、
      旧版关窗口、按生效日取值、`tax_preview` 与税务引擎对账）；迁移自动播种 4 条规则
- [x] M3.4 黄金快照改由 v2 产出：`tools/golden.py --via-v2`（0 差异 PASS）
- [x] M3.5 录入面板：`event_entry.py`（表单模型 / 校验 / 补全 / 预览 / 过账 / 自定义事件）
      + `modules/event_center_module.py`（94 类动态表单，按 17 组过滤 + 搜索）；
      主界面新增「事件中心」入口（`main.py` → `b_event`）
- [x] M3.6 追溯面板：最近事件列表 → 点击出全链路
      （事件 → 载荷 → 哈希链 → 凭证 → 分录 → 分摊 → 单据 → 原件 → 冲销链接）
- [x] M3.7 测试 424 → **516**（+92：projection 19 / reporting 19 / tax_rules 19 /
      event_entry 35）
- [x] M3.8 `tools/verify_m3.py` **10/10 PASS** + `docs/reports/M3-报表与税务.md` + 提交

## M4 步骤（已完成）

- [x] M4.1 `schema/m04_policy.sql`：`policy_packs` 补包体列、`policy_candidates` 补候选列、
      新增 `policy_audit`（哈希链审计表）
- [x] M4.2 `policy_pack.py`：校验器（规范 §4 六项）→ 候选 PENDING → 人工 `confirm` →
      `import_pack` + `apply`（旧包 RETIRED、规则写 `rules` 表）→ `rollback` →
      `rule_for(date)` 回放 → `verify_chain()`；与 `tax_rules` 打通
- [x] M4.3 `v2_projection._policy_sources`：包依据并进 `settings.policy_sources`，
      「政策依据」表零改动吃到真实政策（按文号去重、无包则不变）
- [x] M4.4 测试 516 → **562**（policy_pack 42 + projection 4）；
      `tools/verify_m4.py` **9/9 PASS** + `docs/reports/M4-政策包.md` + 提交

## M5 步骤（已完成）

- [x] M5.1 迁移包规范：`sync_pack.py` + `schema/m05_sync.sql`；`bundle.zip` =
      `manifest.json`（files[] sha256/size、schema_version、device_id、rule_versions、
      pack_version）+ `db_snapshot.sqlite` + `events.jsonl` + `artifacts/` + `packs/`
      + `signature.txt`；改一字节即拒（`verify_bundle`）
- [x] M5.2 双向同步：`merge_events` 事件并集（同 id 同载荷幂等跳过 / 不同载荷进
      `sync_conflicts` / 新事件原样保留对端 `device_id+seq+hash` 链）+ `replay_event`
      重放派生（legs → lines → opening → template 重渲染）→ 凭证/分录/分摊/余额全重算；
      `sync_payload` / `apply_sync`（只追加不改历史，`ack_seq` 单调、增量不丢事件）
- [x] M5.3 离线一键迁出/迁回：`export_bundle(since_seq=)` 全量与增量包、
      `import_bundle` 五步（校验 → schema 只升不降 → 事件合并 → 重放 → 不变量 +
      `migration_log`）、政策包随包走（同 sha 幂等 / 异 sha 进 `PACK` 冲突）、
      CLI 七条命令即"迁出/迁回/校验/同步/冲突裁决"
- [x] M5.4 测试 **595 用例全绿**（新增 `tests/test_sync_pack.py` 33）+
      `tools/_m5_sync_check.py`（SYNC PASS）+ `tools/verify_m5.py`（**11/11 PASS**）
      + `docs/reports/M5-迁移包与同步.md` + 本地提交
- [x] M5.5 覆盖率：非 GUI **88%**（门槛 85%）、v2 新模块 **93%**（门槛 90%，含 sync_pack）；
      黄金快照 0 差异（迁移包不破坏报表）

## M6 步骤（已完成）

- [x] M6.1 同步中枢 `sync_server.py`：`HubStore`（事件/设备/冲突，`RLock` 串行化）
      + 10 条路由（`/health /sync /events /packs /conflicts /conflicts/resolve
      /bundle/export /bundle/import /policy/candidate /docs`）+ `SyncClient`
      （urllib 零新依赖）+ CLI（`--serve/--push/--pull/--conflicts/--resolve/
      --export/--import/--offline/--bundle`）；错误语义 404/400 固定
- [x] M6.2 云端政策候选 `policy_cloud.py`：`parse_policy_text` 本地强解析 +
      `llm_candidate`（broker `hermes-current`，不可达自动降级 `degraded=True`）
      + `validate_candidate` 强校验器（文号/年份差/税率上限/幻觉字段白名单）；
      负向 **34/34** 全拒；确认后走 M4 的 propose → 人确认 → apply → ACTIVE，
      `policy_audit` 哈希链无断裂
- [x] M6.3 面板与接线 `modules/sync_module.py` + `main.py`（`b_sync` + `"sync"` 分支）：
      一键迁出/迁回（`--merge-documents`）、中枢同步、断网降级 U 盘包、
      冲突树裁决、政策候选粘贴→确认；14 个逻辑函数零未覆盖
- [x] M6.4 单据合并决策：`sync_pack.merge_bundle_documents`（artifacts 按 sha256、
      documents 按 doc_id + (doc_type, doc_key) 双重幂等）；`import_bundle(
      merge_documents=True)` + `sync_pack --merge-documents` + 中枢
      `POST /bundle/import?merge=1` + CLI `--merge-documents`；同一张发票不会变两张
- [x] M6.5 测试与门禁：新增 `tests/test_sync_server.py`(33) /
      `tests/test_policy_cloud.py` / `tests/test_sync_module.py`(25) /
      `tests/test_sync_pack.py` +5 → 全量 **718 用例 OK（skipped=3）**；
      `tools/_m6_check.py` M6 PASS；`tools/verify_m6.py` **14/14**
      （非 GUI 87%、v2 新模块 91%、黄金快照 0 差异）；
      报告 `docs/reports/M6-在线同步.md`；运维手册 `docs/v2/10-同步中枢运维.md`；
      本地提交

## M7 步骤（词库 v2）

- [x] M7.1 现状盘点：`vocab_library_small_enterprise.json`（86 条目 / L2 295 / L3 922）
      + `semantic_categories_small_enterprise.json`（105 类 / 769 标签）→ 缺口表
- [x] M7.2 生成器 `scripts/generate_vocab_v2.py`：分批落盘（每批 200 条）、断点续跑、
      去重 / 长度 / 禁用词 / 冲突检测
- [x] M7.3 四层词库落地：L1 ≥ 300 条目、L2 ≥ 3,000 词、L3 ≥ 15,000 短语、
      类别 ≥ 250、标签 ≥ 4,000、消歧规则 ≥ 60 条
- [x] M7.4 覆盖度检查：66 科目 × 正反例，评测集 ≥ 2,000 条
- [x] M7.5 质检门禁：准确率 ≥ 98%、误配 ≤ 0.5%、无回归（黄金快照 0 差异）
- [x] M7.6 `tools/verify_m7.py` + `docs/reports/M7-词库.md` + 本地提交

## M8 步骤（2.0.0 打包发布）

- [x] M8.1 版本号与变更：`config.json` app.version → **2.0.0**；
      `CHANGELOG.md` 的 `[未发布]` 归入 `## [2.0.0] - 2026-12-15`（事件账本 / 在线模式 /
      政策包 / 词库 v2 / Apache-2.0 / schema 2.0.0 / 兼容性）；`README.md` 版本行 + 新增
      「2.0 事件账本」段
- [x] M8.2 `PATENTS.md` 引用核查：文件已删；`small_enterprise.spec` 与
      `scripts/check_public_release.ps1` 均不再要求它；专利状态在 `NOTICE` 披露
      （中国发明专利申请 202610343019.9）→ 无需再修，改为门禁项 `verify_m8.py` 第 13 条
- [x] M8.3 Windows 打包说明 + 测试清单：`docs/v2/11-Windows打包与测试.md`
      （环境 / 5 步打包命令 / 3 个环境变量 / 打包清单逐项理由 / 7 组人工验收清单 /
      Linux 已验 vs Windows 待验 / 已知限制）；exe 由王先生在 Windows 构建
- [x] M8.3b **打包清单补漏**：`small_enterprise.spec` 的 `datas` 原先缺
      `schema/`（建表与升级）与 `event_types_builtin.json`（94 类事件全集）——
      源码跑不炸、**打包后必炸**；两项已补，并升为门禁逐项断言
- [x] M8.4 升级迁移：`tools/upgrade.py`（备份 → 迁移 → 校验三步，固定顺序，
      任一步失败非零退出）+ `tools/_m8_check.py` 冒烟
      （合成 v1 账套 → 3 事件 / 8 分录 / 追溯 3 腿 / 0 违例 / 备份目录生成）
- [x] M8.5 全量测试 + 性能基线：`tools/perf_baseline.py`
      （1 万事件录入 → 余额重算 → 投影 → 30 表导出，四段墙钟耗时 + 阈值门禁）
- [x] M8.6 `tools/verify_m8.py`（15 项门禁）+ `docs/reports/M8-发布.md`
      + 本地提交 + 统一 push（M0–M8）

### M8 实测（2026-12-15，Linux / 本地 35B 环境）

| 项 | 实测 |
| --- | --- |
| 全量测试 | 718 用例 OK（skipped=3） |
| 黄金快照 | 30 表 0 差异（`golden.py --check --via-v2`） |
| 非 GUI 覆盖率 | 87% ≥ 85% |
| v2 新模块覆盖率 | 91% ≥ 90% |
| 词库 v2 | L1 330 / L2 5,728 / L3 35,593；250 类；6,758 标签；98 规则 |
| 词库评测 | 2,273 样本，准确率 **98.2842%**，误配 0.264%，未命中 0.264%，66/66 科目 |
| 升级迁移 | 备份 ✓ / 3 事件 / 8 分录 / 追溯 3 腿 / 0 违例 / schema 2.0.0 |
| 性能基线 | 1 万事件 **11.1 s**（1.11 ms/笔）/ 重放 0.19 s / 投影 1.79 s / 30 表 6.76 s，0 违例；10 万事件 467 s（4.67 ms/笔）、233,337 分录 0 违例（`post_event` 去掉逐笔全表扫描后约 50 倍） |

## v2.0.2 反馈修复与最终审计（2026-12-20）

- [x] 微信好友 **子非鱼** 对 v2.0.1 的实机反馈已完成逐项修复
- [x] 外部云端复审建议已并入；最终轮外部服务不可达，由本地逐文件源码自审、回归与实机证据收口
- [x] 全量测试 **1,043 / 1,043 通过（0 跳过）**
- [x] M8 **15 / 15 PASS**；分支覆盖率 **非 GUI 86.12% / v2 扩围 90.06%**
- [x] M7 **16 / 16 PASS**；330 / 330 词条已审核；规则回归 2,593 条 100%，真实模型独立口语 24/24
- [x] 黄金快照实际比较 **30 张表**，0 差异；政策文号年份容差统一为 10
- [x] 真实平台订单 / 税务 XLS+XLSX / 30 表 / 备份恢复实机验收通过；XLS 以 5,827 张基础发票为准，6,783 行商品明细仅作汇总，不重复计票
- [x] 审计报告：`docs/reports/小企业会计智能记账报税工具-2.0.2-本地自审与实测报告.docx`
