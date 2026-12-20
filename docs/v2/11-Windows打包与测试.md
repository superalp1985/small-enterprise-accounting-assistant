# 11 · Windows 打包与测试（M8）

> 2.0.0 发布口径：**Linux 侧只出源码 + 打包说明 + 测试清单**，
> 实际 `pyinstaller` / Inno Setup 打包与 GUI 实测在 Windows 上做（王秉钦执行）。
> 本文是那一侧的唯一依据；命令、环境变量、清单都与仓库里的脚本一一对应。

---

## 0 环境

| 项 | 要求 |
| --- | --- |
| 系统 | Windows 10/11 x64（`ArchitecturesAllowed=x64compatible`） |
| 打包用 Python | **嵌入式 CPython 3.12**（`small_enterprise.spec` 强制检查 `python.exe`） |
| 开发用 Python | 3.12–3.14 均可（Linux 侧用 3.14 跑测试；打包运行时是 3.12） |
| Inno Setup | 6.x（`installer/*.iss`，`lzma2/normal` + `SolidCompression`） |
| OCR 运行时 | `runtime/ocr/python_deps`（RapidOCR + ONNX Runtime + PDFium，离线） |
| 磁盘 | 打包产物约 1–2 GB（含 `runtime/`、`models/`、`assets/`） |

三个必需环境变量（`installer/*.iss` 与 `scripts/build_windows_release.ps1` 都读它们）：

```powershell
$env:APP_VERSION                  = "2.0.0"
$env:ACCOUNTINGDEMO_PROJECT_ROOT  = "C:\path\to\small-enterprise-accounting-assistant"
$env:ACCOUNTINGDEMO_DIST_DIR      = "$env:ACCOUNTINGDEMO_PROJECT_ROOT\dist\small_enterprise"
$env:ACCOUNTINGDEMO_RELEASE_DIR   = "$env:ACCOUNTINGDEMO_PROJECT_ROOT\release"
$env:ACCOUNTINGDEMO_PYTHON312_ROOT = "C:\path\to\python312-embed"   # 含 python.exe
```

## 1 打包步骤（Windows）

```powershell
cd $env:ACCOUNTINGDEMO_PROJECT_ROOT

# ① 依赖（打包机与开发机同一份 requirements.txt）
python -m venv .venv-py312
.\.venv-py312\Scripts\Activate.ps1
pip install -r requirements.txt pyinstaller

# ② 本地资源（OCR 运行时 / 模型 / 图标；已就绪可跳过）
.\scripts\prepare_local_resources.ps1

# ③ 主程序
pyinstaller .\small_enterprise.spec --noconfirm
#    → dist\small_enterprise\小企业会计智能记账报税工具.exe

# ④ 安装包
& "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" .\installer\small_enterprise.iss
#    → release\小企业会计智能记账报税工具-Setup-2.0.0.exe

# ⑤ 发布前自检（许可/NOTICE/README/第三方声明/图标/版本号）
.\scripts\check_public_release.ps1
```

增量更新（不重打主程序，只换冻结的 launcher）：

```powershell
pyinstaller .\small_enterprise_hotfix.spec --noconfirm
& "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" .\installer\feature_update.iss
& "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" .\installer\ocr_hotfix.iss   # 可选
```

对应脚本：`scripts/build_windows_release.ps1`（③④⑤ 一条龙）、
`scripts/build_feature_update.ps1`、`scripts/build_ocr_hotfix.ps1`。

## 2 打包清单（`small_enterprise.spec` → `datas`）

| 源 | 目标 | 为什么必须在 |
| --- | --- | --- |
| `config.json` | `.` | 应用名与 **版本 2.0.0**；`main.py` 启动即读 |
| `account_catalog_small_enterprise.json` | `.` | 66 科目目录 + 语义索引 |
| `vocab_library_small_enterprise.json` | `.` | 词库 v2（L1 330 / L2 5,212 / L3 17,347） |
| `semantic_categories_small_enterprise.json` | `.` | 250 语义类别 + 98 条消歧规则 |
| **`event_types_builtin.json`** | `.` | **94 类事件全集**；事件中心与 `migrate_v1_v2.py` 都读它 |
| **`schema/`**（m01…m05） | `schema` | **建表与升级**；`ledger.py` 按 `schema/m*.sql` 顺序执行，缺了直接建不出账本 |
| `LICENSE` / `LICENSE_SUMMARY_EN.md` | `.` | Apache-2.0 正文 + 英文摘要 |
| `NOTICE` / `THIRD_PARTY_NOTICES.md` | `.` | 专利披露与第三方声明（`check_public_release.ps1` 强校验） |
| `README.md` | `.` | 版本行与 2.0 事件账本说明 |
| `assets/` | `assets` | 图标等 |
| `models/` | `models` | OCR / 语义模型（离线） |
| `runtime/` + 嵌入式 Python | `runtime`、`runtime/python` | OCR 离线运行时与解释器 |

> ⚠️ M8 修过一个真会炸的漏：`schema/` 与 `event_types_builtin.json`
> 原先不在 `datas` 里 —— 源码跑没问题（`Path(__file__)` 能找到），
> **打包后 `ledger.py` 找不到 `schema/m*.sql`、迁移找不到事件全集**。
> 门禁 `tools/verify_m8.py` 第 3 项现在逐项断言这两条在清单里且文件存在。

隐藏导入：`openpyxl, xlrd, requests, sqlite3, tkinter`；
排除：`pytest, IPython, matplotlib, notebook`。
`binaries` 里与 `runtime/` 重复的扁平 DLL 会被 `is_flat_runtime_duplicate()` 剔掉
（DLL 已在 `runtime/` 下保留，别双份）。

## 3 Windows 测试清单（人工验收，逐项打勾）

### 3.1 安装与启动

- [ ] 安装包装完能启动，标题栏/关于里版本是 **2.0.0**
- [ ] 全新目录首次启动 → 自动建 `v2_ledger.db`，`schema_version=2.0.0`
- [ ] 卸载干净（`DefaultDirName={localappdata}\Programs\SmallEnterpriseAccounting`）
- [ ] 非管理员可安装（`PrivilegesRequired=lowest`）

### 3.2 事件账本（2.0 核心）

- [ ] 事件中心能列出 **94 类**事件（17 组），下拉/搜索可用
- [ ] 录一笔销售事件 → 生成凭证 + 分录，凭证号形如 `V-2026-NNNN`
- [ ] 一分钱追溯：从报表单元格 → 凭证腿 → 事件 → 原始单据，逐层点开都能到
- [ ] DRAFT 事件可改；POSTED 事件只能冲销/调整（改按钮应被拒）
- [ ] 自定义类型兜底可用（`CUSTOM`），三层兜底（调整/冲销/自定义）都能落库
- [ ] 金额显示与合计按整数分，无浮点毛刺；舍入尾差进"差异队列"

### 3.3 报表与导出

- [ ] 30 张导出表全部能出（月度总览 … 政策依据）
- [ ] 会小企 01/02/03 三表数值与 Linux 侧黄金快照一致
- [ ] 「政策依据」表带政策包文号（不是新增 sheet，是列内依据）
- [ ] Excel 打开无修复提示（openpyxl 产出）

### 3.4 老账套升级

- [ ] `python tools/upgrade.py <v1数据目录>` → 备份目录生成 + 迁移 0 违例
- [ ] 升级后余额与 v1 一致（抽 3 个科目对数）
- [ ] 升级前的事件/凭证/发票都能在 v2 里追到（`MIGRATED_FROM_V1` 链）
- [ ] 二次升级幂等（不重复计数）

### 3.5 在线 / 离线

- [ ] 同步中枢连上（默认 `http://127.0.0.1:8020`）→ 推送/拉取正常
- [ ] 两台设备各录一笔 → 合并后事件并集，单据不重复（`?merge=1`）
- [ ] 冲突出现 → 面板人工二选一（本地/远端/忽略）后冲突清零
- [ ] 拔网线 → 自动降级 U 盘迁移包；插回 → 一键迁回
- [ ] 政策候选：云端出候选 → **人点确认**才生效 → 可回滚，审计链无断链

### 3.6 词库与智能录入

- [ ] 自然语言摘要能出候选科目（规则回归集 98.28%；真实本地模型独立语料评测见审计报告）
- [ ] 词库面板：搜索/冲突检查/新增词条可用（新旧两种格式都吃）
- [ ] OCR 扫描件识别可用（离线 `runtime/ocr`）

### 3.7 发布自检

- [ ] `scripts/check_public_release.ps1` 全绿（许可、NOTICE、README、
      第三方声明、图标、版本号、无 PATENTS.md 残留引用）
- [ ] `dist` 里不含 `tests/`、`docs/`、`.git`
- [ ] 增量更新包（feature_update / ocr_hotfix）覆盖安装后主程序仍可用

## 4 Linux 侧已验 / Windows 侧待验

| 已验（Linux，本机） | 待验（Windows） |
| --- | --- |
| 全量 **718** 用例全绿（skipped=3） | 同一套用例在打包产物里跑 |
| `verify_m0…m8` 八道门禁 | Inno Setup 打包 + 安装/卸载 |
| 黄金快照 30 表 **0 差异** | GUI 三块面板（事件中心 / 同步 / 词库）实际点击 |
| 非 GUI 覆盖率 87%、v2 新模块 91% | OCR 真机识别（需要 `models/`） |
| 1 万事件性能基线（见 `docs/reports/M8-发布.md`） | 万级事件在机械盘上的实测 |
| 升级迁移 0 违例（合成账套） | 真实脱敏账套升级 |

> GUI 面板在 Linux 无 `DISPLAY`，只做 `py_compile` + 控制器单测；
> 界面手感、字体、缩放、高分屏这些只能到 Windows 上看。

## 5 已知限制

1. **不做 Windows 自动化**：本机无 Windows，`pyinstaller`/Inno 不在门禁里；
   门禁只静态核对 `spec` 清单与 `check_public_release.ps1` 的必需文件。
2. **PATENTS.md 已删**：专利状态改在 `NOTICE` 披露；
   `spec` 与 `check_public_release.ps1` 都不再要求该文件（M8 已核）。
3. **云端可选**：不配 broker 也能全离线跑；配了才出政策候选。
4. **单账套单设备**：多设备靠同步中枢合并，不做实时多写。
5. **一般纳税人 / 完整企业版**：2.0 只做小微企业，后续里程碑再扩。
