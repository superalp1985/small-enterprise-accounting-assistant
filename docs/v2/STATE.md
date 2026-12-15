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
| M5 | 迁移包与离线工作流（双向合并） | ⬜ |
| M6 | 在线同步 + 云端政策候选 | ⬜ |
| M7 | 词库 v2 四层扩充 | ⬜ |
| M8 | 2.0.0 打包（Windows 由王先生做） | ⬜ |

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

## M5 步骤（迁移包与离线工作流）

- [ ] M5.1 迁移包规范：`pack-*.json` 导出/导入（事件日志追加合并，`device_id`+`seq`）
- [ ] M5.2 双向同步：冲突落事件层，凭证/余额/报表全部派生
- [ ] M5.3 离线一键迁出/迁回（U 盘），两台设备同包 sha256 一致
- [ ] M5.4 测试 + `verify_m5.py` + 报告
