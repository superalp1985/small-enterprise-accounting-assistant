# v2.0 进度（STATE）

> 本文件是断点续做文件。换模型、中断、开新对话时先读它。
> 规则：只改「当前」和「下一步」，完成一项打勾一项。

## 里程碑总览

| 里程碑 | 内容 | 状态 |
| --- | --- | --- |
| M0 | 规范 01–08 + 基线 + 黄金快照 | ✅ 完成（4/4 PASS） |
| M1 | 数据层 v2（整数分 / 新 schema / 迁移 / 哈希链） | ✅ 完成（6/6 PASS） |
| M2 | 事件中心 + 强追溯（94 类 + 自定义） | 🟡 进行中 |
| M3 | 报表与税务（30 表改接 + 三税规则化） | ⬜ |
| M4 | 政策包（候选 → 人工确认 → 签名生效/回滚） | ⬜ |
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

## M2 步骤（当前）

- [ ] M2.1 `events.py`：94 类事件模板装载 + 模板 DSL 校验器 + 自定义事件（CUSTOM）
- [ ] M2.2 事件 → 分摊 → 分录 → 凭证 生成器（`post_event` 全链路，含平台结算恒等式）
- [ ] M2.3 冲销 / 反过账 / 差异队列（differences 状态机）
- [ ] M2.4 追溯面板数据接口补「报表单元格」层
- [ ] M2.5 `tests/test_event_coverage.py`：66 科目 × 94 事件全覆盖断言
- [ ] M2.6 每类事件 ≥ 1 正 1 负用例（≥ 80 新增）
- [ ] M2.7 `tools/verify_m2.py`（非 GUI ≥ 85%、v2 新模块 ≥ 90%）+ `docs/reports/M2-事件与追溯.md` + 提交

覆盖率门槛（M1 起）：**非 GUI ≥ 85%**

## 命令速查

```bash
VENV=~/ai/accounting-erp/.venv          # 项目 venv（不要用系统 python）
REPO=~/ai/accounting-erp/small-enterprise-accounting-assistant

# 全量测试
cd $REPO && $VENV/bin/python -m unittest discover -s tests -v

# 全周期验收（30 表）
cd $REPO && ACCOUNTINGDEMO_FULL_CYCLE_ROOT=/tmp/fc-root \
  ACCOUNTINGDEMO_FULL_CYCLE_OUTPUT=/tmp/fc-report.json \
  $VENV/bin/python main.py --full-cycle-test

# 里程碑验收
cd $REPO && $VENV/bin/python tools/verify_m0.py    # M1 起换成 verify_m1.py …

# 覆盖率（非 GUI 口径）
cd $REPO && $VENV/bin/python -m coverage run --source=. -m unittest discover -s tests && \
  $VENV/bin/python -m coverage report --omit="modules/*,main.py,management_dialogs.py,text_context_menu.py,tests/*,installer/*,scripts/*,tools/*"
```

## 环境事实

- 本机 Ubuntu + 双 2080 Ti；本项目在 Linux 上只做**数据层与测试**，Windows GUI/打包由王先生在 Windows 上做
- git remote 已改 SSH（`git@github.com:superalp1985/small-enterprise-accounting-assistant.git`）
- 许可：Apache-2.0（`4af1be7`）
- push 策略：**全部里程碑完成后统一推**，中途只本地 commit
