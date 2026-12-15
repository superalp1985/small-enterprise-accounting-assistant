#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/generate_vocab_v2.py — 四层词库 v2 生成器（M7）。

种子来源：现有词库（86 条）、66 科目目录、105 语义类别、5 个一人公司行业模板、
6 个内容平台结算字段、6 种票种。全部确定性生成（同一输入 → 同一输出，可复算）。

产出：
  vocab_library_small_enterprise.json      L1/L2/L3 词库（v2 schema，列表化）
  semantic_categories_small_enterprise.json 类别 + tag_index + disambiguation
  vocab_eval_small_enterprise.jsonl        评测集（≥2,000 条，66 科目正反例）
  docs/v2/vocab_batches/batch-NNNN.jsonl   分批落盘（每批 200 条，可断点续跑）

用法：
  ../.venv/bin/python scripts/generate_vocab_v2.py            # 全量生成
  ../.venv/bin/python scripts/generate_vocab_v2.py --resume   # 断点续跑
  ../.venv/bin/python scripts/generate_vocab_v2.py --limit 40 # 只跑前 40 个科目（试跑）
  ../.venv/bin/python scripts/generate_vocab_v2.py --check    # 只质检不写盘
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from account_catalog import (account_index, layer_words, load_account_catalog)

VOCAB_PATH = ROOT / "vocab_library_small_enterprise.json"
CATEGORY_PATH = ROOT / "semantic_categories_small_enterprise.json"
EVAL_PATH = ROOT / "vocab_eval_small_enterprise.jsonl"
CATALOG_PATH = ROOT / "account_catalog_small_enterprise.json"
BATCH_DIR = ROOT / "docs" / "v2" / "vocab_batches"
STATE_PATH = ROOT / "docs" / "v2" / "vocab_v2.state.json"

BATCH_SIZE = 200
VERSION = 2

# 门槛（00-实施计划 §7 与 07-词库规范 §6）
MIN_L1 = 300
MIN_L2 = 3000
MIN_L3 = 15000
MIN_CATEGORIES = 250
MIN_TAGS = 4000
MIN_RULES = 60
MIN_EVAL = 2000
MAX_CATEGORIES = 250          # 提示词预算：类别太多会让 4K 上下文超限

# 类别优先级（越小越优先保留）
KIND_PRIORITY = {"manual_review": 0, "legacy": 0, "rule": 1, "platform": 2,
                 "document": 3, "template": 4, "industry": 5,
                 "industry_detail": 6, "detail_pair": 8}


def category_kind(info: Dict[str, Any]) -> str:
    """类别优先级判定（只在裁剪时使用，不落盘）。"""
    if info.get("manual_review"):
        return "manual_review"
    dimension = str(info.get("dimension") or "")
    if dimension == "disambiguation":
        return str(info.get("rule_kind") or "rule")
    return {"doc_kind": "document", "platform": "platform",
            "template": "template", "industry_detail": "industry_detail",
            "industry": "industry"}.get(dimension, "legacy")

MAX_LEN = {1: 14, 2: 18, 3: 30}
BANNED = ("备注", "其他费用", "??", "abc", "xxx", "测试词", "待补")

# 6 个内容平台（来自语义类别 metadata.platform_scope）
PLATFORMS = ("抖音/抖店", "快手/快手小店", "微信视频号/微信小店", "小红书",
             "哔哩哔哩", "淘宝直播")
PLATFORM_SHORT = ("抖店", "快手小店", "视频号小店", "小红书店铺", "B站", "淘宝直播")
DOC_KINDS = ("增值税普通发票", "增值税专用发票", "数电票", "红字发票",
             "未开票收入", "平台结算单")

# 费用/收入/款项类的书面同义后缀与限定前缀（L2 生成用）
# 裸"费"不进后缀表（会造出"押金费""开发费"这类不成词/抢词的组合）
FEE_SUFFIXES = ("费用", "开支", "支出", "花销", "开销", "相关费用")
MONEY_SUFFIXES = ("款", "款项")
COST_SUFFIXES = ("成本", "业务成本")
REVENUE_SUFFIXES = ("收入", "款项收入")
SUFFIX_STRIP = ("费用", "开支", "支出", "花销", "开销", "款项", "款项收入",
                "成本", "收入", "业务", "经费")
# 已经以这些结尾的词干不要再叠后缀（否则出现"管理费用费""暂收款费"）
DANGLING_ENDINGS = ("费", "款", "金", "成本", "收入", "费用", "经费", "开支",
                    "支出", "花销", "开销", "业务")
L2_PREFIXES = {
    "资产类": ("应收", "已收", "未收", "预付", "本期", "相关"),
    "负债类": ("应付", "已付", "未付", "预收", "本期", "相关"),
    "所有者权益类": ("本期", "年末", "相关"),
    "成本类": ("本期", "归集", "分摊", "相关"),
    "损益类": ("本期", "当月", "上月", "全年", "日常", "经营", "相关"),
}

# 口语/场景框架（L3 生成用）；{w} 是词，{ind}/{plat}/{doc} 是限定词
# 方向性第二层词：同一个裸词（押金）靠动词区分科目
L2_SEEDS: Dict[Tuple[str, str], List[str]] = {
    ("1221", ""): ["支付押金", "交押金", "押金付出", "借出押金", "垫付押金"],
    ("2241", ""): ["收取押金", "收到押金", "押金收入", "应付押金", "暂收押金"],
    ("1001", ""): ["现金开支", "库存现金支出", "零用现金开支"],
}

# 第二层兜底限定语（只在常见词形全被占用时启用，保证跨科目唯一）
FALLBACK_QUALIFIERS = ("入账", "核算", "口径", "明细", "台账", "归集",
                       "确认", "报销")

L3_FRAMES = (
    "{w}报销", "{w}发票", "{w}付款", "{w}转账", "{w}结算", "{w}明细",
    "{w}台账", "{w}入账", "付了{w}", "交了{w}", "买了{w}", "买了{w}的钱",
    "上月{w}", "{w}费用", "老板{w}", "{w}怎么记", "{w}记哪个科目",
    "{w}要不要发票", "{w}计入", "一笔{w}", "日常{w}", "本月{w}",
)
L3_INDUSTRY_PREFIX = ("咨询行业", "软件公司", "电商店铺", "内容工作室", "维修安装队")
L3_PLATFORM_FRAMES = ("{plat}{w}", "{plat}的{w}", "{plat}{w}结算")


# ---------------------------------------------------------------- 额外 L1 词表
# (subject_code, subject_detail) → 标准术语 / 书面说法。人工整理，生成器只负责
# 去重、长度、冲突与分层。
EXTRA_L1: Dict[Tuple[str, str], List[str]] = {
    ("5601", ""): ["广告费", "推广费", "宣传费", "展览费", "销售佣金", "运输费",
                   "包装费", "装卸费", "保险费", "销售服务费"],
    ("5602", ""): ["办公费", "差旅费", "业务招待费", "通讯费", "会议费", "培训费",
                   "咨询费", "技术服务费", "车辆使用费", "房租物业费", "水电费",
                   "中介机构费", "劳动保护费", "辞退福利", "开办费", "诉讼费",
                   "绿化费", "资料费", "印刷费", "快递费", "财产保险费",
                   "审计费", "评估费", "代理费"],
    ("5602", "办公费"): ["文具采购", "办公用品采购", "打印耗材"],
    ("5602", "差旅费"): ["出差费用", "交通住宿费"],
    ("5602", "业务招待费"): ["客情维护费", "商务接待费"],
    ("5602", "职工教育经费"): ["教育经费", "职工培训经费"],
    ("5603", ""): ["利息支出", "银行手续费", "汇兑损益", "现金折扣", "账户管理费",
                   "手续费支出", "融资费用"],
    ("5403", ""): ["城建税", "教育费附加", "地方教育附加", "印花税", "房产税",
                   "城镇土地使用税", "车船税", "及附加税费"],
    ("5711", ""): ["罚款支出", "捐赠支出", "非常损失", "资产盘亏损失", "滞纳金",
                   "赔偿金支出", "违约支出"],
    ("5301", ""): ["政府补助收入", "违约金收入", "盘盈利得", "赔偿收入",
                   "无需支付款项", "接受捐赠"],
    ("5001", ""): ["销售收入", "服务收入", "工程款收入", "门票收入", "会员收入",
                   "订单收入", "劳务收入"],
    ("5051", ""): ["材料销售", "出租收入", "代购收入", "加工收入", "租金收入",
                   "下脚料收入"],
    ("2211", ""): ["应付工资", "社保费", "公积金", "福利费", "工会经费",
                   "职工教育经费", "奖金", "津贴补贴"],
    ("2221", ""): ["应交增值税", "销项税额", "进项税额", "应交所得税", "应交城建税",
                   "应交印花税", "代扣个人所得税", "应交房产税"],
    ("1221", ""): ["员工借支", "代垫款", "赔款", "暂付款", "存出保证金"],
    ("2241", ""): ["暂收款", "股东垫款", "代扣代缴", "应付租金", "存入保证金",
                   "代收款项", "应付赔偿款"],
    ("1123", ""): ["订金", "预付货款", "预付租金", "预付服务费", "采购定金"],
    ("2203", ""): ["预收款", "订金收入", "会员储值", "预付卡余额", "定金"],
    ("4301", ""): ["研发费用", "资本化支出", "费用化支出", "试制费", "开发支出",
                   "研发人工", "研发材料"],
    ("4101", ""): ["车间水电费", "车间折旧费", "车间物料消耗", "机物料消耗",
                   "车间办公费", "间接制造费用"],
    ("4001", ""): ["直接材料", "直接人工", "制造费用转入", "生产工人工资",
                   "生产领料"],
    ("1601", ""): ["机器设备", "办公设备", "运输工具", "管理设备", "电子设备"],
    ("1602", ""): ["设备折旧", "房屋折旧", "累计计提折旧"],
    ("1604", ""): ["安装工程支出", "装修工程支出", "基建工程支出"],
    ("1605", ""): ["工程专用材料", "基建物资", "待安装设备"],
    ("1701", ""): ["软件资产", "专利权", "商标权", "著作权", "特许权"],
    ("1702", ""): ["软件摊销", "专利权摊销", "累计摊销额"],
    ("1801", ""): ["长期待摊支出", "装修摊销", "开办费摊销", "大修理支出"],
    ("1001", ""): ["库存现金", "备用金", "零用现金"],
    ("1002", ""): ["银行存款", "对公账户存款", "基本户存款"],
    ("1012", ""): ["支付宝企业账户", "微信商户余额", "银行汇票存款", "外埠存款"],
    ("1122", ""): ["应收客户款", "赊销款", "待收货款", "应收服务费"],
    ("1121", ""): ["商业汇票", "银行承兑汇票", "应收票据款"],
    ("2202", ""): ["应付供应商款", "赊购款", "待付货款", "应付服务费"],
    ("2201", ""): ["商业汇票负债", "应付承兑汇票", "开出票据"],
    ("2001", ""): ["短期贷款", "流动资金借款", "经营周转借款"],
    ("2501", ""): ["长期贷款", "项目贷款", "三年期借款"],
    ("3001", ""): ["股东出资", "注册资本", "资本金", "投资者投入"],
    ("3002", ""): ["资本溢价", "股本溢价", "接受捐赠资本"],
    ("3101", ""): ["法定盈余公积", "任意盈余公积", "提取公积金"],
    ("3103", ""): ["当年利润", "年度损益", "结转利润"],
    ("3104", ""): ["未分配利润", "股东分红", "利润分配"],
    ("5801", ""): ["企业所得税", "所得税费用", "季度所得税"],
    ("5111", ""): ["投资收益", "分红收入", "理财收益", "处置投资收益"],
    ("1405", ""): ["商品库存", "库存货品", "外购商品"],
    ("1403", ""): ["原材料库存", "生产材料", "辅助材料"],
    ("1411", ""): ["低值易耗品", "包装物", "周转用具"],
}

# 平台结算字段（L1/L2 用；种子 77–86 已有大部分，这里补通用说法）
PLATFORM_TERMS = {
    "抖店": ["抖店结算", "抖店货款", "抖店佣金", "抖店保证金", "抖店投流"],
    "快手小店": ["快手结算", "快手货款", "快分销佣金", "快手保证金", "磁力金牛投流"],
    "视频号小店": ["视频号结算", "视频号货款", "优选联盟佣金", "视频号保证金"],
    "小红书店铺": ["小红书结算", "小红书货款", "蒲公英商单", "聚光投放", "薯条加热"],
    "B站": ["B站结算", "花火商单", "创作激励", "充电计划", "直播打赏"],
    "淘宝直播": ["淘宝联盟结算", "淘宝客佣金", "热浪佣金", "万相台推广"],
}

# 消歧规则种子：(A 科目, B 科目, 触发词, 判据, 优先词 → 优先科目明细)
DISAMBIG_SEEDS = [
    (("5602", "差旅费"), ("5602", "业务招待费"),
     ["餐", "饭", "吃", "宴请", "住宿", "车票", "机票"],
     "看票据品名：住宿/交通→差旅费，餐费/烟酒→业务招待费"),
    (("5602", "办公费"), ("5602", "职工教育经费"),
     ["笔", "纸", "打印", "墨", "课程", "培训", "报名"],
     "看品名：文具耗材→办公费，课程资料→职工教育经费"),
    (("5602", "技术服务费"), ("4301", ""),
     ["维护", "运维", "开发", "研发", "技术"],
     "对外提供/采购技术服务→技术服务费，自有项目研发→研发支出"),
    (("5601", "平台推广投流"), ("5601", ""),
     ["千川", "投流", "推广", "买量", "加热"],
     "平台内投放→平台推广投流，平台外广告→销售费用"),
    (("5001", "平台带货佣金"), ("5601", "平台推广投流"),
     ["佣金", "分成", "投流", "充值"],
     "收佣金→带货佣金收入，付投流→平台推广投流"),
    (("5001", "平台销售退回"), ("5001", ""),
     ["退货", "退款", "仅退款", "拒收"],
     "冲减当期收入用销售退回，正常出库用主营业务收入"),
    (("1012", "平台待结算款"), ("1002", ""),
     ["钱包", "可提现", "结算账户", "待结算"],
     "钱在平台钱包→其他货币资金，已到银行→银行存款"),
    (("1221", "平台保证金"), ("2241", ""),
     ["保证金", "押金", "冻结"],
     "平台冻结的押金→其他应收款（平台保证金），收对方的→其他应付款"),
    (("2211", ""), ("5602", "职工教育经费"),
     ["工资", "社保", "公积金", "培训", "教育"],
     "计提薪酬→应付职工薪酬，实际报销培训→职工教育经费"),
    (("2221", ""), ("5403", ""),
     ["增值税", "所得税", "城建税", "印花税", "附加"],
     "计提税金→应交税费，税金及附加进损益→营业税金及附加"),
    (("6601", ""), ("5602", ""),
     ["管理", "行政", "日常"],
     "管理组织发生的→管理费用，销售过程发生的→销售费用"),
    (("5401", ""), ("4001", ""),
     ["成本", "结转", "生产"],
     "生产归集→生产成本，随收入结转→主营业务成本"),
    (("1601", ""), ("1801", ""),
     ["设备", "装修", "摊销", "折旧"],
     "达到可使用状态→固定资产，受益期跨年以上→长期待摊费用"),
    (("1701", ""), ("1801", ""),
     ["软件", "专利", "摊销"],
     "无形资产→无形资产摊销，其他长期支出→长期待摊费用"),
    (("2203", ""), ("1123", ""),
     ["预收", "预付", "订金", "定金"],
     "先收钱后交付→预收账款，先付款后收货→预付账款"),
    (("2202", ""), ("1123", ""),
     ["应付", "预付", "采购"],
     "欠供应商→应付账款，先付供应商→预付账款"),
    (("5301", ""), ("2401", ""),
     ["补助", "补贴", "政府"],
     "与收益相关且当期→营业外收入，需分期→递延收益"),
    (("5711", ""), ("5301", ""),
     ["罚款", "捐赠", "赔偿", "处置"],
     "净流出→营业外支出，净流入→营业外收入"),
    (("5111", ""), ("1131", ""),
     ["分红", "股利", "利息"],
     "已宣告未收→应收股利，确认损益→投资收益"),
    (("4101", ""), ("5602", ""),
     ["车间", "工厂", "生产部门"],
     "生产车间间接费用→制造费用，行政管理部门→管理费用"),
    (("4401", ""), ("4403", ""),
     ["工程", "施工", "机械", "台班"],
     "合同施工成本→工程施工，机械作业支出→机械作业"),
    (("1401", ""), ("1403", ""),
     ["采购", "材料", "入库"],
     "计划成本采购→材料采购，已验收入库→原材料"),
    (("1402", ""), ("1405", ""),
     ["在途", "未入库", "库存"],
     "货款已付未入库→在途物资，已入库商品→库存商品"),
    (("3103", ""), ("3104", ""),
     ["利润", "分红", "结转"],
     "年度结转→本年利润，分配环节→利润分配"),
    (("3001", ""), ("3002", ""),
     ["出资", "溢价", "资本"],
     "等于注册资本→实收资本，超出部分→资本公积"),
]


# ---------------------------------------------------------------- 工具
def _norm(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).casefold()


def valid_word(word: str, layer: int) -> bool:
    word = str(word or "").strip()
    if len(word) < 2 or len(word) > MAX_LEN[layer]:
        return False
    if any(bad in word for bad in BANNED):
        return False
    return bool(re.search(r"[\u4e00-\u9fffA-Za-z0-9]", word))


def subject_label(catalog_accounts: Dict[str, Dict[str, Any]], code: str,
                  detail: str = "") -> str:
    account = catalog_accounts.get(code)
    if not account:
        return ""
    base = f"{account['code']} {account['name']}"
    return f"{base}-{detail}" if detail else base


class Owner:
    """全局词表归属表：同一个词只允许一个科目拥有（否则记冲突）。"""

    def __init__(self):
        self.l1: Dict[str, str] = {}
        self.l2: Dict[str, str] = {}
        self.l3: Dict[str, str] = {}
        self.conflicts: List[Dict[str, str]] = []

    def claim(self, table: Dict[str, str], word: str, key: str,
              kind: str) -> bool:
        if not word:
            return False
        token = _norm(word)
        if token in table:
            if table[token] != key:
                self.conflicts.append({"word": word, "kind": kind,
                                       "owner": table[token], "newcomer": key})
            return False
        table[token] = key
        return True


# ---------------------------------------------------------------- 生成
def build_seeds(catalog: Dict[str, Any], accounts: Dict[str, Dict[str, Any]]
                ) -> List[Dict[str, Any]]:
    """把现有 86 条词库升级成 v2 schema（改词不改 id）。"""
    raw = json.loads(VOCAB_PATH.read_text(encoding="utf-8"))
    records: List[Dict[str, Any]] = []
    for item in raw:
        code = str(item.get("subject_code") or "").strip()
        detail = str(item.get("subject_detail") or "").strip()
        account = accounts.get(code)
        if not account:
            continue
        records.append({
            "id": int(item.get("id") or len(records) + 1),
            "layer": 1,
            "input": str(item.get("input", "")).strip(),
            "subject_code": code,
            "subject_detail": detail,
            "direction": "D" if str(account.get("normal_balance", "")).startswith("借") else "C",
            "tags": _tags_for(account, detail),
            "industry": [],
            "platform": None,
            "doc_kind": None,
            "layer2": layer_words(item.get("layer2")),
            "layer3": layer_words(item.get("layer3")),
            "logic": str(item.get("logic") or "").strip() or "内置种子词库",
            "overlap_risk": str(item.get("overlap_risk") or "低"),
            "distinction_rule": str(item.get("distinction_rule") or ""),
            "negative": layer_words(item.get("negative")),
            "reviewed": True,
            "source": "内置",
            "version": VERSION,
        })
    return records


def _tags_for(account: Dict[str, Any], detail: str) -> List[str]:
    tags = [str(account.get("class", "")).replace("类", "")]
    if detail:
        tags.append(detail)
    else:
        tags.append(str(account.get("name", "")))
    return [t for t in tags if t]


def extra_l1_records(catalog: Dict[str, Any], accounts: Dict[str, Dict[str, Any]],
                     owner: Owner, start_id: int) -> List[Dict[str, Any]]:
    """EXTRA_L1 + 平台结算字段 → 新 L1 记录。"""
    records: List[Dict[str, Any]] = []
    next_id = start_id
    for (code, detail), words in EXTRA_L1.items():
        if code not in accounts:
            continue
        for word in words:
            if not owner.claim(owner.l1, word, f"{code}|{detail}", "L1"):
                continue
            if not valid_word(word, 1):
                continue
            records.append(_new_record(next_id, word, code, detail, accounts,
                                       source="生成器", layer=1))
            next_id += 1
    for short, words in PLATFORM_TERMS.items():
        for word in words:
            code, detail = _platform_subject(short, word)
            if not owner.claim(owner.l1, word, f"{code}|{detail}", "L1"):
                continue
            if not valid_word(word, 1):
                continue
            records.append(_new_record(next_id, word, code, detail, accounts,
                                       source="生成器", layer=1, platform=short))
            next_id += 1
    return records


def _platform_subject(short: str, word: str) -> Tuple[str, str]:
    """平台词归到哪个科目：结算→1012，佣金收入→5001，投流→5601，保证金→1221。"""
    if any(k in word for k in ("结算", "货款", "钱包", "待结算")):
        return "1012", "平台待结算款"
    if any(k in word for k in ("佣金", "商单", "激励", "打赏", "充电", "分成")):
        if any(k in word for k in ("投流", "推广", "加热", "投放", "金牛", "聚光",
                                   "薯条", "万相台")):
            return "5601", "平台推广投流"
        if any(k in word for k in ("激励", "打赏", "充电")):
            return "5001", "创作者激励与打赏"
        return "5001", "平台带货佣金" if "佣金" in word else "内容商业合作收入"
    if any(k in word for k in ("投流", "推广", "加热", "投放", "金牛", "聚光",
                               "薯条", "万相台")):
        return "5601", "平台推广投流"
    if "保证金" in word or "押金" in word:
        return "1221", "平台保证金"
    return "5601", "平台技术服务费"


def _new_record(rid: int, word: str, code: str, detail: str,
                accounts: Dict[str, Dict[str, Any]], *, source: str,
                layer: int = 1, platform: Optional[str] = None,
                industry: Optional[List[str]] = None,
                doc_kind: Optional[str] = None) -> Dict[str, Any]:
    account = accounts[code]
    return {
        "id": rid,
        "layer": layer,
        "input": word,
        "subject_code": code,
        "subject_detail": detail,
        "direction": "D" if str(account.get("normal_balance", "")).startswith("借") else "C",
        "tags": _tags_for(account, detail),
        "industry": list(industry or []),
        "platform": platform,
        "doc_kind": doc_kind,
        "layer2": [],
        "layer3": [],
        "logic": f"《小企业会计准则》{account['name']}"
                 + (f"-{detail}" if detail else "") + " 的标准说法",
        "overlap_risk": "低",
        "distinction_rule": "",
        "negative": [],
        "reviewed": False,
        "source": source,
        "version": VERSION,
    }


def _bases(stem: str) -> List[str]:
    """去掉书面后缀得到词干（只去掉不成词的部分）。"""
    out = {stem}
    for suffix in SUFFIX_STRIP:
        if stem.endswith(suffix) and len(stem) - len(suffix) >= 2:
            out.add(stem[: -len(suffix)])
    if stem.endswith("费") and len(stem) >= 3:
        out.add(stem[:-1])
    if stem.endswith(("款", "金")) and len(stem) >= 5:
        out.add(stem[:-1])
    return sorted(out, key=len, reverse=True)


def layer2_words(record: Dict[str, Any], accounts: Dict[str, Dict[str, Any]],
                 owner: Owner) -> List[str]:
    """L2 书面同义词：词干后缀变体 + 账务限定前缀（确定性、全局去重）。"""
    word = record["input"]
    detail = record.get("subject_detail") or ""
    account = accounts.get(record["subject_code"], {})
    name = str(account.get("name", ""))
    cls = str(account.get("class", ""))
    stems = {stem for stem in {word, detail, name} if stem}
    suffixes = list(FEE_SUFFIXES)
    if any(stem.endswith(("款", "金", "账款")) for stem in stems):
        suffixes += list(MONEY_SUFFIXES)
    if "成本" in cls or "成本" in name:
        suffixes += list(COST_SUFFIXES)
    if "损益" in cls and str(account.get("normal_balance", "")) == "贷":
        suffixes += list(REVENUE_SUFFIXES)
    prefixes = list(L2_PREFIXES.get(cls, ("本期", "相关")))

    key = _key(record)
    out: List[str] = []
    for stem in sorted(stems, key=len, reverse=True):
        for base in _bases(stem):
            if len(base) < 2:
                continue
            dangling = next((end for end in DANGLING_ENDINGS if base.endswith(end)), "")
            for suffix in suffixes:
                if dangling and (suffix.startswith(dangling)
                                 or dangling.startswith(suffix)):
                    continue
                cand = base + suffix
                if valid_word(cand, 2) and owner.claim(owner.l2, cand, key, "L2"):
                    out.append(cand)
        for prefix in prefixes:
            cand = prefix + stem
            if valid_word(cand, 2) and owner.claim(owner.l2, cand, key, "L2"):
                out.append(cand)
    if not out:
        # 兜底：常见词形全被别的科目占用时，用「自有词 + 限定语」造唯一词。
        # 必须保持全局唯一，否则同一词落到两个科目 = 确定性规则冲突。
        own = [str(record["input"])] + [
            word for word in (str(record.get("subject_detail") or ""), name)
            if word and word != record["input"]]
        for qualifier in FALLBACK_QUALIFIERS:
            for stem in own:
                cand = stem + qualifier
                if valid_word(cand, 2) and owner.claim(owner.l2, cand, key, "L2"):
                    out.append(cand)
            if out:
                break
    if not out:
        for prefix in prefixes:
            for stem in own:
                cand = prefix + stem
                if valid_word(cand, 2) \
                        and owner.claim(owner.l2, cand, key, "L2"):
                    out.append(cand)
    return out[:20]


def _merge_words(existing: Iterable[str], fresh: Iterable[str],
                 limit: int) -> List[str]:
    """种子词优先保留，再生成词补位（去重、截断）。"""
    out: List[str] = []
    seen = set()
    for word in list(existing) + list(fresh):
        cleaned = str(word).strip()
        token = _norm(cleaned)
        if not cleaned or token in seen:
            continue
        seen.add(token)
        out.append(cleaned)
        if len(out) >= limit:
            break
    return out


def _key(record: Dict[str, Any]) -> str:
    return f"{record['subject_code']}|{record.get('subject_detail') or ''}"


def layer3_phrases(record: Dict[str, Any], owner: Owner,
                   industries: List[str], limit: int = 50) -> List[str]:
    """L3 口语/场景短语：框架 × 本条词 × 行业/平台/票种限定（确定性、全局去重）。"""
    key = _key(record)
    words = [record["input"]] + layer_words(record.get("layer2"))[:3]
    out: List[str] = []
    for word in words:
        for frame in L3_FRAMES:
            cand = frame.format(w=word)
            if valid_word(cand, 3) and owner.claim(owner.l3, cand, key, "L3"):
                out.append(cand)
        for prefix in industries:
            cand = f"{prefix}{word}"
            if valid_word(cand, 3) and owner.claim(owner.l3, cand, key, "L3"):
                out.append(cand)
    for frame in L3_PLATFORM_FRAMES:
        for short in PLATFORM_SHORT:
            cand = frame.format(plat=short, w=record["input"])
            if valid_word(cand, 3) and owner.claim(owner.l3, cand, key, "L3"):
                out.append(cand)
    for doc in DOC_KINDS:
        cand = f"{doc}{record['input']}"
        if valid_word(cand, 3) and owner.claim(owner.l3, cand, key, "L3"):
            out.append(cand)
    return out[:limit]


def industry_templates(catalog: Dict[str, Any]) -> List[Tuple[str, List[str]]]:
    """5 个一人公司模板 → (行业短词, 常见业务词)。"""
    out: List[Tuple[str, List[str]]] = []
    for label, profile in (catalog.get("templates") or {}).items():
        if not profile.get("solo_company_template"):
            continue
        businesses = [str(b) for b in profile.get("common_businesses", [])][:8]
        short = re.split(r"[与和]", label)[0]
        out.append((short, businesses))
    return out


# ---------------------------------------------------------------- 语义类别
def fold_rule_triggers(records: List[Dict[str, Any]], rules: List[Dict[str, Any]],
                       owner: Owner) -> int:
    """消歧触发词并进 A 侧记录的第三层 —— 触发词必须能被词库接住。"""
    by_key = {_key(rec): rec for rec in records}
    added = 0
    for rule in rules:
        target = by_key.get(f"{rule['a_code']}|{rule.get('a_detail') or ''}")
        if target is None:
            continue
        for word in rule.get("triggers", [])[:4]:
            word = str(word).strip()
            if len(word) < 2 or not valid_word(word, 3):
                continue          # 单字触发词不参与匹配，留给 AI
            if owner.claim(owner.l3, word, _key(target), "L3"):
                target.setdefault("layer3", []).append(word)
                added += 1
            elif word not in layer_words(target.get("layer3")):
                # 词已被别的科目占用也并进来：第三层允许共词，
                # 由消歧规则的同分裁决决定谁优先（L1/L2 才要求全局唯一）。
                target.setdefault("layer3", []).append(word)
                added += 1
    return added


def build_categories(catalog: Dict[str, Any], accounts: Dict[str, Dict[str, Any]],
                     records: List[Dict[str, Any]],
                     old: Dict[str, Any]) -> Dict[str, Any]:
    """类别 ≥ MIN_CATEGORIES、tag_index ≥ MIN_TAGS、disambiguation ≥ MIN_RULES。"""
    categories: Dict[str, Dict[str, Any]] = {}
    for name, info in (old.get("categories") or {}).items():
        entry = {
            "tags": [str(t) for t in info.get("tags", [])],
            "subjects": [str(s) for s in info.get("subjects", [])],
        }
        # 老词库的说明字段原样带走（人工拆分复核提示依赖 review_message）
        for key, value in info.items():
            if key not in ("tags", "subjects"):
                entry[key] = value
        categories[str(name)] = entry

    by_subject: Dict[str, List[str]] = {}
    for record in records:
        label = subject_label(accounts, record["subject_code"],
                              record.get("subject_detail") or "")
        by_subject.setdefault(label, []).append(record["input"])

    # 行业专属类别（5 模板 × 每个模板的常见业务）
    industry_words: Dict[str, List[str]] = {}
    for short, businesses in industry_templates(catalog):
        industry_words[short] = businesses
        for biz in businesses:
            name = f"{short}·{biz}"
            if name in categories:
                continue
            categories[name] = {"tags": [biz], "subjects": [],
                                "industry": short, "dimension": "industry"}
            for label, words in by_subject.items():
                if any(_norm(biz) in _norm(w) or _norm(w) in _norm(biz) for w in words[:5]):
                    categories[name]["subjects"].append(label)

    # 行业模板的建议明细 → 行业专属词集类别
    for label, profile in (catalog.get("templates") or {}).items():
        if not profile.get("solo_company_template"):
            continue
        details = profile.get("recommended_details") or {}
        for code, values in sorted(details.items()):
            account = accounts.get(str(code))
            if not account:
                continue
            for detail in [str(d) for d in values if str(d).strip()][:6]:
                name = f"{label}·{detail}"
                if name in categories:
                    continue
                words = sorted({r["input"] for r in records
                                if r["subject_code"] == str(code)
                                and (r.get("subject_detail") or "") == detail})[:20]
                categories[name] = {
                    "tags": words or [detail],
                    "subjects": [subject_label(accounts, str(code), detail)],
                    "industry": label, "dimension": "industry_detail",
                }

    # 行业模板本身（11 个）
    for label, profile in (catalog.get("templates") or {}).items():
        name = f"行业模板·{label}"
        if name in categories:
            continue
        codes = [str(c) for c in profile.get("enabled_codes", [])][:20]
        categories[name] = {
            "tags": [str(accounts[c]["name"]) for c in codes if c in accounts],
            "subjects": [subject_label(accounts, c, "") for c in codes if c in accounts],
            "dimension": "template",
        }

    # 平台类别（6）
    for short in PLATFORM_SHORT:
        name = f"平台结算·{short}"
        words = [w for w, r in
                 ((rec["input"], rec) for rec in records)
                 if r.get("platform") == short]
        categories[name] = {
            "tags": sorted(set(words))[:40] or [short],
            "subjects": sorted({subject_label(accounts, r["subject_code"],
                                              r.get("subject_detail") or "")
                                for r in records if r.get("platform") == short}),
            "platform": short, "dimension": "platform",
        }

    # 票种类别（6）
    for doc in DOC_KINDS:
        categories[f"票种·{doc}"] = {
            "tags": [doc], "subjects": [], "doc_kind": doc,
            "dimension": "doc_kind",
        }

    # 消歧类别（重叠对）
    for rule in disambiguation_rules(catalog, accounts, records):
        name = f"消歧·{rule['a_detail'] or rule['a_name']}／{rule['b_detail'] or rule['b_name']}"
        if name in categories:
            continue
        categories[name] = {
            "tags": list(rule["triggers"]),
            "subjects": [rule["a_label"], rule["b_label"]],
            "dimension": "disambiguation",
            "rule_id": rule["rule_id"],
            "rule_kind": rule.get("kind", "rule"),
        }

    # 类别数量裁剪（提示词预算）：低优先级先丢，同类别保持插入顺序
    if len(categories) > MAX_CATEGORIES:
        order = {name: i for i, name in enumerate(categories)}
        ranked = sorted(categories,
                        key=lambda name: (KIND_PRIORITY.get(
                            category_kind(categories[name]), 9),
                            order[name]))
        categories = {name: categories[name] for name in ranked[:MAX_CATEGORIES]}
    for info in categories.values():
        info.pop("rule_kind", None)
    return {"categories": categories, "industry_words": industry_words}


def disambiguation_rules(catalog: Dict[str, Any],
                         accounts: Dict[str, Dict[str, Any]],
                         records: List[Dict[str, Any]]
                         ) -> List[Dict[str, Any]]:
    """消歧规则 ≥ MIN_RULES：种子 25 条 + 同科目明细对 + 行业/平台/票种规则。"""
    rules: List[Dict[str, Any]] = []
    seen = set()

    def _label(code: str, detail: str) -> Tuple[str, str]:
        account = accounts.get(code) or {}
        return (str(account.get("name", "")), str(detail or ""))

    def add(a_code: str, a_detail: str, b_code: str, b_detail: str,
            triggers: List[str], text: str, prefer: str = ""):
        a_name, a_det = _label(a_code, a_detail)
        b_name, b_det = _label(b_code, b_detail)
        token = (a_code, a_det, b_code, b_det)
        if token in seen:
            return
        seen.add(token)
        rules.append({
            "rule_id": f"DR-{len(rules) + 1:03d}",
            "a": f"{a_code} {a_name}" + (f"-{a_det}" if a_det else ""),
            "a_code": a_code, "a_name": a_name, "a_detail": a_det,
            "a_label": subject_label(accounts, a_code, a_det),
            "b": f"{b_code} {b_name}" + (f"-{b_det}" if b_det else ""),
            "b_code": b_code, "b_name": b_name, "b_detail": b_det,
            "b_label": subject_label(accounts, b_code, b_det),
            "triggers": [str(t) for t in triggers],
            "text": text, "prefer": prefer,
            "kind": "detail_pair" if (a_code and a_code == b_code) else "rule",
        })

    for (a_code, a_detail), (b_code, b_detail), triggers, text in DISAMBIG_SEEDS:
        if a_code in accounts and b_code in accounts:
            add(a_code, a_detail, b_code, b_detail, triggers, text)

    # 同科目不同明细 → 消歧规则（从词库自动取对）
    by_code: Dict[str, List[Dict[str, Any]]] = {}
    for record in records:
        by_code.setdefault(record["subject_code"], []).append(record)
    for code, group in sorted(by_code.items()):
        details = sorted({r.get("subject_detail") or "" for r in group})
        for i in range(len(details)):
            for j in range(i + 1, len(details)):
                a, b = details[i], details[j]
                wa = sorted(r["input"] for r in group
                            if (r.get("subject_detail") or "") == a)[:3]
                wb = sorted(r["input"] for r in group
                            if (r.get("subject_detail") or "") == b)[:3]
                add(code, a, code, b, wa + wb,
                    f"同为 {accounts[code]['name']}：含「{'、'.join(wa)}」→ {a or '无明细'}；"
                    f"含「{'、'.join(wb)}」→ {b or '无明细'}")

    # 行业 / 平台 / 票种规则
    for short, businesses in industry_templates(catalog):
        add("5602", "", "5601", "", businesses[:4],
            f"{short}行业：行政后勤类进管理费用，获客与销售类进销售费用")
    for doc in DOC_KINDS:
        add("5001", "", "2203", "", [doc, "开票", "预收"],
            f"{doc}：已履约开票→主营业务收入，未履约先收款→预收账款")
    for short in PLATFORM_SHORT:
        add("1012", "平台待结算款", "1002", "", [short, "钱包", "提现"],
            f"{short}：钱在平台钱包→其他货币资金，已提现到银行→银行存款")
    return rules


def build_tag_index(categories: Dict[str, Any], records: List[Dict[str, Any]],
                    accounts: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """tag_index：类别标签 + 词库 L1/L2 词 → [{category, subjects}]。"""
    index: Dict[str, List[Dict[str, Any]]] = {}

    def add(tag: str, category: str, subject: str,
            subjects: Optional[List[str]] = None):
        tag = str(tag).strip()
        if len(tag) < 1:
            return
        entries = index.setdefault(tag, [])
        for entry in entries:
            if entry["category"] == category:
                for value in [subject] + list(subjects or []):
                    if value and value not in entry["subjects"]:
                        entry["subjects"].append(value)
                return
        seeded = [subject] if subject else []
        for value in (subjects or []):
            if value and value not in seeded:
                seeded.append(value)
        entries.append({"category": category, "subjects": seeded})

    for name, info in categories.items():
        subjects = [str(x) for x in info.get("subjects", []) if str(x).strip()]
        for tag in info.get("tags", []):
            add(tag, name, "", subjects)
        for subject in subjects:
            add(subject, name, "", subjects)

    label_of = {rec["id"]: subject_label(accounts, rec["subject_code"],
                                         rec.get("subject_detail") or "")
                for rec in records}
    owner_of: Dict[str, str] = {}
    for name, info in categories.items():
        for subject in info.get("subjects", []):
            owner_of.setdefault(subject, name)
    for rec in records:
        label = label_of[rec["id"]]
        category = owner_of.get(label, "")
        for word in [rec["input"]] + layer_words(rec.get("layer2")):
            add(word, category or label, label)
    return index


# ---------------------------------------------------------------- 评测集
def build_eval(records: List[Dict[str, Any]], accounts: Dict[str, Dict[str, Any]],
               rules: List[Dict[str, Any]], owner: Owner) -> List[Dict[str, Any]]:
    """≥ MIN_EVAL 条：每条 L1 记录出 1 正例 + 2 同义词 + 3 口语短语，再加重难例。"""
    samples: List[Dict[str, Any]] = []
    for record in records:
        code = record["subject_code"]
        detail = record.get("subject_detail") or ""
        expect = {"subject_code": code, "detail": detail}
        words = [record["input"]] + layer_words(record.get("layer2"))[:2] \
            + layer_words(record.get("layer3"))[:3]
        for word in words[:6]:
            samples.append({
                "input": word,
                "expect": expect,
                "tags": record.get("tags", []),
                "hard": False,
                "source": "vocab",
                "layer": 1 if word == record["input"] else 2,
            })
    # 重难例：消歧触发词
    for rule in rules:
        for trigger in rule["triggers"][:2]:
            samples.append({
                "input": trigger,
                "expect": {"subject_code": rule["a_code"],
                           "detail": rule["a_detail"]},
                "expect_alt": rule["b_label"],
                "tags": ["消歧"],
                "hard": True,
                "source": "disambiguation",
                "rule_id": rule["rule_id"],
            })
    # 反例：跨科目负例（A 的词不该配到 B）
    pairs = [(r["a_label"], r["b_label"], r["triggers"][:1]) for r in rules]
    for a_label, b_label, triggers in pairs:
        if not triggers or not triggers[0]:
            continue
        samples.append({
            "input": triggers[0],
            "expect": {"subject_code": "", "detail": ""},
            "expect_in": [a_label, b_label],
            "tags": ["反例"],
            "hard": True,
            "source": "negative",
        })
    return samples


# ---------------------------------------------------------------- 质检与落盘
def quality_report(records: List[Dict[str, Any]], categories: Dict[str, Any],
                   tag_index: Dict[str, Any], rules: List[Dict[str, Any]],
                   samples: List[Dict[str, Any]], owner: Owner,
                   accounts: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    l1 = [r for r in records if r.get("layer") == 1]
    l2_words = {w for r in records for w in layer_words(r.get("layer2"))}
    l3_words = {w for r in records for w in layer_words(r.get("layer3"))}
    covered = {r["subject_code"] for r in l1}
    missing = sorted(set(accounts) - covered)
    dup_inputs = _duplicates([r["input"] for r in l1])
    over_len = [w for w in (l2_words | l3_words)
                if len(w) > MAX_LEN[3]]
    return {
        "L1": len(l1), "L2": len(l2_words), "L3": len(l3_words),
        "categories": len(categories), "tags": len(tag_index), "rules": len(rules),
        "eval": len(samples),
        "subjects_covered": f"{len(covered & set(accounts))}/{len(accounts)}",
        "subjects_missing_l1": missing,
        "duplicate_inputs": dup_inputs,
        "too_long": over_len[:10],
        "conflicts": len(owner.conflicts),
        "banned_hits": [w for w in (l1 and [r["input"] for r in l1])
                        if any(b in w for b in BANNED)][:10],
        "thresholds": {"L1": MIN_L1, "L2": MIN_L2, "L3": MIN_L3,
                       "categories": MIN_CATEGORIES, "tags": MIN_TAGS,
                       "rules": MIN_RULES, "eval": MIN_EVAL},
    }


def _duplicates(words: Iterable[str]) -> List[str]:
    seen, dups = set(), []
    for word in words:
        token = _norm(word)
        if token in seen:
            dups.append(word)
        seen.add(token)
    return dups


def load_state() -> Dict[str, Any]:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"done_ids": [], "batches": 0}


def save_state(state: Dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=1,
                                     sort_keys=True), encoding="utf-8")


def write_batch(index: int, payload: List[Dict[str, Any]]) -> Path:
    BATCH_DIR.mkdir(parents=True, exist_ok=True)
    path = BATCH_DIR / f"batch-{index:04d}.jsonl"
    with path.open("w", encoding="utf-8") as handle:
        for item in payload:
            handle.write(json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n")
    return path


def generate(limit_subjects: Optional[int] = None, resume: bool = False,
             check_only: bool = False) -> Dict[str, Any]:
    catalog = load_account_catalog(CATALOG_PATH)
    accounts = account_index(catalog)
    old_semantic = json.loads(CATEGORY_PATH.read_text(encoding="utf-8"))
    state = load_state() if resume else {"done_ids": [], "batches": 0}
    owner = Owner()

    seeds = build_seeds(catalog, accounts)
    records: List[Dict[str, Any]] = list(seeds)
    for rec in seeds:
        owner.claim(owner.l1, rec["input"], _key(rec), "L1")
        for word in rec.get("layer2", []):
            owner.claim(owner.l2, word, _key(rec), "L2")
        for word in rec.get("layer3", []):
            owner.claim(owner.l3, word, _key(rec), "L3")

    codes = sorted(accounts)
    if limit_subjects:
        codes = codes[:limit_subjects]
    new_records = extra_l1_records(catalog, accounts, owner,
                                   start_id=max(r["id"] for r in records) + 1)
    # 只保留启用科目（limit 试跑时按科目裁剪）
    allowed = set(codes)
    new_records = [r for r in new_records if r["subject_code"] in allowed]
    records.extend(new_records)

    industries = [short for short, _ in industry_templates(catalog)]
    batches: List[List[Dict[str, Any]]] = []
    done = set(state.get("done_ids", []))
    for start in range(0, len(records), BATCH_SIZE):
        chunk = records[start:start + BATCH_SIZE]
        if resume and all(rec["id"] in done for rec in chunk):
            continue
        for rec in chunk:
            seeds2 = L2_SEEDS.get((rec["subject_code"],
                                   rec.get("subject_detail") or ""), [])
            for word in seeds2:
                owner.claim(owner.l2, word, _key(rec), "L2")
            kept2 = _merge_words(layer_words(rec.get("layer2")), seeds2, 60)
            kept3 = layer_words(rec.get("layer3"))
            fresh2 = layer2_words(rec, accounts, owner)
            fresh3 = layer3_phrases(rec, owner, industries, limit=60)
            rec["layer2"] = _merge_words(kept2, fresh2, 60)
            rec["layer3"] = _merge_words(kept3, fresh3, 120)
            for word in rec["layer2"]:
                owner.claim(owner.l2, word, _key(rec), "L2")
            for word in rec["layer3"]:
                owner.claim(owner.l3, word, _key(rec), "L3")
        batches.append(chunk)

    rules = disambiguation_rules(catalog, accounts, records)
    fold_count = fold_rule_triggers(records, rules, owner)
    cat_data = build_categories(catalog, accounts, records, old_semantic)
    categories = cat_data["categories"]
    tag_index = build_tag_index(categories, records, accounts)
    samples = build_eval(records, accounts, rules, owner)

    report = quality_report(records, categories, tag_index, rules, samples,
                            owner, accounts)

    if check_only:
        return {"report": report, "records": records, "categories": categories,
                "tag_index": tag_index, "rules": rules, "samples": samples,
                "batches": batches}

    # 落盘：词库 + 语义 + 评测集 + 分批文件 + 状态
    VOCAB_PATH.write_text(json.dumps(records, ensure_ascii=False, indent=1),
                          encoding="utf-8")
    semantic = {
        "categories": categories,
        "tag_index": tag_index,
        "disambiguation": rules,
        "platforms": list(PLATFORMS),
        "platform_short": list(PLATFORM_SHORT),
        "doc_kinds": list(DOC_KINDS),
        "industries": industries,
        "metadata": dict(old_semantic.get("metadata") or {}),
    }
    semantic["metadata"].update({
        "vocab_version": VERSION,
        "category_count": len(categories),
        "tag_count": len(tag_index),
        "disambiguation_count": len(rules),
        "generated_by": "scripts/generate_vocab_v2.py",
    })
    CATEGORY_PATH.write_text(json.dumps(semantic, ensure_ascii=False, indent=1),
                             encoding="utf-8")
    with EVAL_PATH.open("w", encoding="utf-8") as handle:
        for sample in samples:
            handle.write(json.dumps(sample, ensure_ascii=False,
                                    sort_keys=True) + "\n")
    for i, batch in enumerate(batches, start=1):
        write_batch(i, [dict(rec, layer=rec.get("layer", 1)) for rec in batch])
    state = {"done_ids": [r["id"] for r in records], "batches": len(batches),
             "version": VERSION}
    save_state(state)
    return {"report": report, "records": records, "categories": categories,
            "tag_index": tag_index, "rules": rules, "samples": samples,
            "batches": batches}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="四层词库 v2 生成器")
    ap.add_argument("--resume", action="store_true", help="断点续跑")
    ap.add_argument("--limit", type=int, default=0, help="只用前 N 个科目（试跑）")
    ap.add_argument("--check", action="store_true", help="只质检不写盘")
    args = ap.parse_args(argv)

    out = generate(limit_subjects=args.limit or None, resume=args.resume,
                   check_only=args.check)
    print(json.dumps(out["report"], ensure_ascii=False, indent=1))
    report = out["report"]
    thresholds = report["thresholds"]
    ok = (report["L1"] >= thresholds["L1"] and report["L2"] >= thresholds["L2"]
          and report["L3"] >= thresholds["L3"]
          and report["categories"] >= thresholds["categories"]
          and report["tags"] >= thresholds["tags"]
          and report["rules"] >= thresholds["rules"]
          and report["eval"] >= thresholds["eval"]
          and not report["subjects_missing_l1"])
    print(f"质检：{'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
