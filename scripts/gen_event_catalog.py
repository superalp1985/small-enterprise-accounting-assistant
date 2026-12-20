#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 docs/v2/09-事件类型全集.md（事件类型注册表 + 66 科目覆盖矩阵）。"""
import json, sys
from pathlib import Path

REPO = Path("/home/ubuntu/ai/accounting-erp/small-enterprise-accounting-assistant")

# code, 名称, 分组, 场景, 借贷模板, 必填字段（简化）
E = [
 # ── A 资金与支付 ──
 ("OPENING_BALANCE","期初建账","建账","建账日录入各科目期初余额","各科目 / 对应科目（可空）","余额、日期、科目"),
 ("BANK_RECEIPT","银行收款","资金","银行到账：客户回款、其他收款","银行存款 / 应收账款 或 其他应付款 等","金额、日期、对方、用途"),
 ("BANK_PAYMENT","银行付款","资金","银行付款：费用、采购、税款、工资等","应付/费用/应交税费 / 银行存款","金额、日期、对方、用途"),
 ("BANK_TRANSFER","内部划转","资金","基本户↔一般户、银行↔现金存取、第三方支付提现","转入账户 / 转出账户","金额、日期、转出/转入账户"),
 ("BANK_FEE","银行手续费","资金","账户管理费、转账手续费、网银费","财务费用-手续费 / 银行存款","金额、日期、费率说明"),
 ("BANK_INTEREST","存款利息","资金","活期/定期利息入账","银行存款 / 财务费用-利息收入","金额、日期"),
 ("CASH_RECEIPT","现金收款","资金","收到现金（零售、零星）","库存现金 / 主营业务收入 等","金额、日期、摘要"),
 ("CASH_PAYMENT","现金付款","资金","现金支付零星费用","XX 费用 / 库存现金","金额、日期、摘要"),
 ("PETTY_CASH","备用金","资金","借支备用金 / 报销冲账 / 归还","其他应收款-备用金 ↔ 费用、库存现金","金额、日期、经办人"),
 ("THIRD_PARTY_RECEIPT","第三方支付收款","资金","支付宝/微信/收款码到账","其他货币资金 / 应收账款","金额、日期、平台、手续费"),
 ("THIRD_PARTY_PAYMENT","第三方支付付款","资金","支付宝/微信对外付款","费用/应付 / 其他货币资金","金额、日期、平台"),
 ("PLATFORM_SETTLEMENT","平台结算入账","资金","抖店/快手/视频号/小红书/淘宝直播结算单（净额拆分）","其他货币资金(净额) + 销售费用-佣金/手续费 / 主营业务收入、应交税费","结算单号、货款、佣金、手续费、扣保证金、退款、税额"),
 ("PLATFORM_FEE","平台投流/推广费","资金","投流、千川、推广、达人坑位费","销售费用-广告宣传/平台费 / 银行存款/其他货币资金","金额、日期、平台、项目"),
 ("DEPOSIT_RECEIVED","收押金/保证金","资金","收客户押金、保证金","银行存款 / 其他应付款","金额、日期、对方"),
 ("DEPOSIT_REFUND","退押金/保证金","资金","退还客户押金、扣款转收入","其他应付款 / 银行存款（扣款部分转其他业务收入）","金额、日期、对方、扣款原因"),

 # ── B 销售与收入 ──
 ("SALE_INVOICED","开票销售","销售","销项发票（普票/专票/数电票/带清单）","应收账款 或 银行存款 / 主营业务收入 + 应交税费-应交增值税","发票号、金额、税额、税率、购方"),
 ("SALE_UNINVOICED","未开票收入","销售","已收款或已发货未开票","应收账款/银行存款 / 主营业务收入 + 应交税费","金额、日期、对方"),
 ("SALE_RETURN","销售退回","销售","退货退款、销项红字发票","主营业务收入 + 应交税费（红字） / 应收账款/银行存款","原发票号、退货金额、日期"),
 ("SALE_DISCOUNT","销售折让/折扣","销售","价格折让、折扣","主营业务收入（红字） / 应收账款","原单号、折让金额"),
 ("SALE_RECEIPT","销售收款核销","销售","收到货款并核销应收账款","银行存款/其他货币资金 / 应收账款","金额、日期、核销单号"),
 ("ADVANCE_RECEIPT","预收款","销售","发货前收定金/预付款","银行存款 / 预收账款","金额、日期、合同号"),
 ("ADVANCE_RECOGNIZE","预收确认收入","销售","发货/服务完成确认收入并冲预收","预收账款 / 主营业务收入 + 应交税费","合同号、确认金额、日期"),
 ("SALE_SERVICE_CONFIRM","服务收入确认","销售","按完工进度或一次性确认服务收入","应收账款 / 主营业务收入 + 应交税费","合同号、进度、金额"),
 ("OTHER_BUSINESS_INCOME","其他业务收入","销售","租金、材料销售、废料收入等","银行存款/应收账款 / 其他业务收入 + 其他业务成本","金额、项目、对应成本"),

 # ── C 采购、存货与成本 ──
 ("PURCHASE_INVOICED","采购发票入库","采购","进项发票采购入库（小规模不抵扣，价税合计入成本）","库存商品/原材料 / 应付账款","发票号、金额、税额、税率、销方"),
 ("PURCHASE_ESTIMATE","暂估入库","采购","货到票未到，月末暂估","原材料/库存商品 / 应付账款-暂估","金额、日期、供货方"),
 ("PURCHASE_PAYMENT","采购付款","采购","支付供应商货款","应付账款/预付账款 / 银行存款","金额、日期、核销单号"),
 ("PURCHASE_RETURN","采购退货","采购","退货退款，进项红字","应付账款/其他应收款 / 原材料/库存商品","原发票号、退货金额、日期"),
 ("PREPAYMENT","预付款","采购","预付供应商定金/订金","预付账款 / 银行存款","金额、日期、合同号"),
 ("PREPAYMENT_OFFSET","预付核销","采购","发票到达冲预付","库存商品/原材料 / 预付账款","合同号、金额"),
 ("INVENTORY_IN","存货入库","存货","采购/生产/其他入库","原材料/库存商品 / 生产成本/应付账款","数量、单价、金额、日期"),
 ("INVENTORY_OUT","存货出库/结转成本","存货","销售出库结转成本","主营业务成本 / 库存商品","出库单号、数量、成本"),
 ("INVENTORY_COUNT","盘点盈亏","存货","盘盈盘亏（先入待处理财产损溢）","原材料/库存商品 ↔ 待处理财产损溢","盘点单号、盈亏数量金额"),
 ("INVENTORY_LOSS","存货毁损报废","存货","毁损、报废、变质","待处理财产损溢 / 原材料/库存商品","损失金额、原因"),
 ("CONSIGN_PROCESSING","委托加工物资","存货","发出材料委托加工、收回","委托加工物资 ↔ 原材料（加工费进成本）","合同号、发出/收回金额"),
 ("PRODUCTION_ISSUE","生产领料","成本","生产领用原材料、人工、制造费用归集","生产成本 / 原材料、应付职工薪酬、制造费用","领料单、成本要素"),
 ("PRODUCTION_COMPLETE","完工入库","成本","生产成本转库存商品","库存商品 / 生产成本","完工单、数量、成本"),
 ("MANUFACTURING_OVERHEAD","制造费用归集/分配","成本","车间水电、折旧、机物料、分配","制造费用 / 原材料、累计折旧；分配转生产成本","费用项目、金额、分配依据"),
 ("RND_EXPENSE","研发支出","成本","研发领料、人工、费用化或资本化","研发支出-费用化/资本化 / 原材料、应付职工薪酬；转管理费用或无形资产","项目、金额、阶段"),
 ("CONSTRUCTION_COST","工程施工成本","成本","建筑业：合同成本归集与结算","工程施工 / 原材料、应付职工薪酬、机械作业","项目、合同号、金额"),
 ("BIOLOGICAL_ASSET","生物资产","资产","消耗性/生产性生物资产购置、饲养、折旧","消耗性/生产性生物资产 / 银行存款；生物资产累计折旧","类别、数量、金额"),

 # ── D 票据 ──
 ("NOTE_RECEIVED","收到应收票据","票据","收到商业汇票（银行/商业承兑）","应收票据 / 应收账款","票号、金额、到期日"),
 ("NOTE_ENDORSED","票据背书转让","票据","背书支付货款","应付账款/原材料 / 应收票据","票号、金额、被背书人"),
 ("NOTE_DISCOUNTED","票据贴现","票据","贴现、贴现息","银行存款、财务费用 / 应收票据","票号、票面、贴现息"),
 ("NOTE_HONORED","票据到期兑付","票据","到期承付/拒付","银行存款（或应收账款） / 应收票据","票号、金额、结果"),
 ("NOTE_PAYABLE_ISSUED","开出应付票据","票据","开出商业汇票","原材料/应付账款 / 应付票据","票号、金额、到期日"),
 ("NOTE_PAYABLE_PAID","应付票据到期付款","票据","票据到期划款","应付票据 / 银行存款","票号、金额"),

 # ── E 费用 ──
 ("EXPENSE","费用报销","费用","管理/销售/研发/财务费用报销（按明细科目）","销售费用/管理费用/研发支出/财务费用 / 银行存款/其他应收款","金额、日期、明细科目、部门、发票号"),
 ("EXPENSE_ACCRUAL","计提费用","费用","月末计提水电、租金、服务费等","管理费用/销售费用 / 其他应付款 或 预付账款","期间、金额、项目"),
 ("PREPAID_EXPENSE","预付待摊费用","费用","预付一年房租、保险费等","预付账款/长期待摊费用 / 银行存款","金额、期间、受益期"),
 ("AMORTIZATION","摊销","费用","长期待摊费用、预付租金、装修费按月摊销","管理费用/销售费用 / 长期待摊费用 或 预付账款","期间、摊销金额、剩余期"),
 ("TRAVEL","差旅费","费用","差旅报销（交通、住宿、补贴）","管理费用-差旅费 / 银行存款/库存现金","日期、行程、票据、金额"),
 ("ENTERTAINMENT","业务招待","费用","招待客户餐饮住宿礼品","管理费用-业务招待费 / 银行存款/库存现金","日期、人数、事由、金额"),

 # ── F 人工薪酬 ──
 ("PAYROLL_ACCRUAL","计提工资","人工","月末计提应付工资（含社保个人/企业部分）","管理费用/销售费用/生产成本 / 应付职工薪酬","月份、人员、应发、企业社保"),
 ("PAYROLL_PAYMENT","发放工资","人工","发放上月工资、代扣个税与社保","应付职工薪酬 / 银行存款、应交税费-个税、其他应付款","发放月份、实发、代扣"),
 ("SOCIAL_INSURANCE","社保公积金","人工","缴纳社保、公积金（企业部分 + 代扣个人部分）","应付职工薪酬/其他应付款 / 银行存款","月份、企业部分、个人部分"),
 ("IIT_WITHHOLD","代扣代缴个税","人工","工资薪金代扣个税","应付职工薪酬 / 应交税费-应交个人所得税","月份、税额、人数"),
 ("EMPLOYEE_ADVANCE","员工借支","人工","员工借款、报销冲账、还款","其他应收款 / 库存现金、银行存款","经办人、金额、用途"),
 ("SEVERANCE","辞退福利","人工","解除劳动关系补偿","管理费用 / 应付职工薪酬","人员、金额、日期"),

 # ── G 资产 ──
 ("FA_PURCHASE","固定资产购置","资产","购入机器、车辆、设备（含不需要安装）","固定资产 / 银行存款/应付账款","资产名称、原值、税额、日期、使用年限"),
 ("FA_DEPRECIATION","计提折旧","资产","按月计提折旧","管理费用/制造费用/销售费用 / 累计折旧","期间、资产、折旧额"),
 ("FA_DISPOSAL","固定资产处置","资产","出售、转让固定资产","固定资产清理、累计折旧 / 固定资产；净额转营业外收支","资产、原值、已提折旧、处置价"),
 ("FA_SCRAP","固定资产报废毁损","资产","报废、毁损、丢失","固定资产清理、累计折旧 / 固定资产；损失转营业外支出","资产、原因、残值"),
 ("CIP_START","在建工程投入","资产","工程物资、工程款、安装费投入","在建工程 / 银行存款、工程物资","项目、金额、进度"),
 ("CIP_COMPLETE","在建工程转固","资产","完工验收转固定资产","固定资产 / 在建工程","项目、转固金额、日期"),
 ("IA_PURCHASE","无形资产购置","资产","软件、专利、商标、土地使用权","无形资产 / 银行存款","名称、原值、摊销年限"),
 ("IA_AMORTIZATION","无形资产摊销","资产","按月摊销","管理费用 / 累计摊销","期间、金额"),
 ("LOW_VALUE","周转材料/低值易耗品","资产","领用低值易耗品、周转材料摊销","管理费用/制造费用 / 周转材料","品名、数量、金额"),
 ("FINANCIAL_ASSET","投资业务","资产","短期投资、长期债券/股权投资（取得、股息、处置）","短期投资/长期股权投资/应收股利 / 银行存款","标的、金额、类型"),

 # ── H 税费 ──
 ("VAT_ACCRUAL","增值税计提","税","小规模：销售计提 1%/3% 应交增值税；免税销售额不计提","应收账款 / 主营业务收入、应交税费-应交增值税","期间、销售额、征收率、免税标识"),
 ("VAT_PAYMENT","缴纳增值税","税","季末/月末缴纳增值税","应交税费-应交增值税 / 银行存款","期间、金额、完税凭证"),
 ("SURCHARGE","附加税费","税","城建税、教育费附加、地方教育附加（可能减免）","营业税金及附加 / 应交税费","期间、计税基数、税（费）率"),
 ("STAMP_DUTY","印花税","税","购销合同、账簿、实收资本印花税","营业税金及附加 / 应交税费-印花税","税目、计税依据、税率"),
 ("CIT_PROVISION","企业所得税预缴","税","季度/月度预缴计算与缴纳","所得税费用 / 应交税费-应交企业所得税","期间、利润总额、小型微利判定、减免"),
 ("CIT_ANNUAL","企业所得税汇算","税","年度汇算清缴补税/退税","所得税费用（或以前年度损益调整口径）/ 应交税费","年度、申报税额、已预缴"),
 ("IIT_BUSINESS","经营所得个税","税","个体户/个人独资企业季度预缴与汇算","所得税费用 / 应交税费-应交个人所得税","期间、所得额、税额"),
 ("OTHER_TAX","其他税费","税","残保金、工会经费、房产税、城镇土地使用税、车船税等","管理费用/营业税金及附加 / 应交税费","税种、计税依据、期间"),

 # ── I 筹资、往来与权益 ──
 ("CAPITAL_CONTRIBUTION","投入资本","权益","股东实缴出资、增资、股本溢价","银行存款/固定资产 / 实收资本、资本公积","股东、金额、出资方式、日期"),
 ("CAPITAL_REDUCTION","减资/退股","权益","股东减资、股权转让退资","实收资本/资本公积 / 银行存款","股东、金额、决议日期"),
 ("SHAREHOLDER_LOAN","股东借款","权益","向股东借款、归还股东借款","银行存款 / 其他应付款-股东；归还相反","股东、金额、日期"),
 ("LOAN_DRAWDOWN","取得借款","筹资","银行短期/长期借款到账","银行存款 / 短期借款、长期借款","银行、金额、期限、利率"),
 ("LOAN_REPAYMENT","偿还借款","筹资","归还本金","短期借款/长期借款 / 银行存款","金额、日期、合同"),
 ("LOAN_INTEREST","借款利息","筹资","计提或支付利息","财务费用-利息支出（或应付利息）/ 银行存款、应付利息","期间、金额、利率"),
 ("OTHER_RECEIVABLE_PAYABLE","其他应收付","往来","押金、代垫款、代收代付","其他应收款/其他应付款 / 银行存款","对方、金额、事由"),
 ("PROFIT_APPROPRIATION","利润分配","权益","提取盈余公积、分配股利、转未分配利润","利润分配 / 盈余公积、应付利润","年度、比例、金额"),

 # ── J 损益、期间与兜底 ──
 ("OTHER_INCOME","营业外收入","损益","罚款收入、赔偿、其他收入","银行存款/其他应收款 / 营业外收入","金额、事由"),
 ("OTHER_EXPENSE","营业外支出","损益","罚款、滞纳金、公益捐赠、非常损失","营业外支出 / 银行存款/其他应付款","金额、事由"),
 ("GOVERNMENT_GRANT","政府补助","损益","收到稳岗补贴、税收返还、项目补助","银行存款 / 递延收益 或 营业外收入","项目、金额、文件号、是否递延"),
 ("BAD_DEBT","坏账损失","损益","确实无法收回的应收款项（小企业准则计入营业外支出）","营业外支出 / 应收账款、其他应收款","对方、金额、核销依据"),
 ("PERIOD_CLOSE","期末结转损益","期间","月末结转损益类科目到本年利润","主营业务收入等 / 本年利润；本年利润 / 各费用","期间"),
 ("YEAR_CLOSE","年度结转","期间","年末本年利润→利润分配","本年利润 / 利润分配-未分配利润","年度"),
 ("ADJUSTMENT","调账分录","兜底","前期差错、审计调整、税务稽查调整等","用户指定（借/贷科目、金额）","摘要、借贷行、金额"),
 ("REVERSAL","红冲/冲销","兜底","整单冲销或部分冲销原凭证","与原凭证反向","原凭证号、冲销金额、原因"),
 ("CUSTOM","自定义事件","兜底","用户自建模板（语法与内置一致）","用户在模板中定义","模板 ID、入参、摘要"),
]

GROUP_ORDER = ["建账","资金","销售","采购","存货","成本","资产","票据","费用","人工","税","权益","筹资","往来","损益","期间","兜底"]

# 66 科目 → 事件覆盖
COVER = {
 "1001":["CASH_RECEIPT","CASH_PAYMENT","BANK_TRANSFER","PETTY_CASH","EXPENSE","EMPLOYEE_ADVANCE"],
 "1002":["BANK_RECEIPT","BANK_PAYMENT","BANK_TRANSFER","BANK_FEE","BANK_INTEREST","LOAN_DRAWDOWN","LOAN_REPAYMENT","CAPITAL_CONTRIBUTION","SALE_RECEIPT","PURCHASE_PAYMENT","THIRD_PARTY_RECEIPT","THIRD_PARTY_PAYMENT","DEPOSIT_RECEIVED","DEPOSIT_REFUND","ADVANCE_RECEIPT","PREPAYMENT","PAYROLL_PAYMENT","SOCIAL_INSURANCE","VAT_PAYMENT","CIT_PROVISION","SURCHARGE","STAMP_DUTY","OTHER_TAX","IIT_WITHHOLD","SHAREHOLDER_LOAN","CAPITAL_REDUCTION"],
 "1012":["THIRD_PARTY_RECEIPT","THIRD_PARTY_PAYMENT","PLATFORM_SETTLEMENT","PLATFORM_FEE","DEPOSIT_RECEIVED"],
 "1101":["FINANCIAL_ASSET"],
 "1121":["NOTE_RECEIVED","NOTE_ENDORSED","NOTE_DISCOUNTED","NOTE_HONORED","SALE_INVOICED"],
 "1122":["SALE_INVOICED","SALE_UNINVOICED","SALE_RETURN","SALE_DISCOUNT","SALE_RECEIPT","SALE_SERVICE_CONFIRM","BAD_DEBT","NOTE_HONORED"],
 "1123":["PREPAYMENT","PREPAYMENT_OFFSET"],
 "1131":["FINANCIAL_ASSET"],
 "1132":["FINANCIAL_ASSET","LOAN_INTEREST"],
 "1221":["OTHER_RECEIVABLE_PAYABLE","EMPLOYEE_ADVANCE","PETTY_CASH","DEPOSIT_RECEIVED","BAD_DEBT"],
 "1401":["PURCHASE_INVOICED"],
 "1402":["PURCHASE_INVOICED"],
 "1403":["PURCHASE_INVOICED","INVENTORY_IN","INVENTORY_OUT","INVENTORY_COUNT","INVENTORY_LOSS","PRODUCTION_ISSUE","CONSIGN_PROCESSING"],
 "1404":["INVENTORY_IN","INVENTORY_OUT"],
 "1405":["PURCHASE_INVOICED","INVENTORY_IN","INVENTORY_OUT","INVENTORY_COUNT","INVENTORY_LOSS","PRODUCTION_COMPLETE"],
 "1407":["SALE_INVOICED","INVENTORY_IN"],
 "1408":["CONSIGN_PROCESSING"],
 "1411":["LOW_VALUE","INVENTORY_IN"],
 "1421":["BIOLOGICAL_ASSET"],
 "1501":["FINANCIAL_ASSET"],
 "1511":["FINANCIAL_ASSET"],
 "1601":["FA_PURCHASE","CIP_COMPLETE","FA_DISPOSAL","FA_SCRAP"],
 "1602":["FA_DEPRECIATION","FA_DISPOSAL","FA_SCRAP"],
 "1604":["CIP_START","CIP_COMPLETE"],
 "1605":["CIP_START"],
 "1606":["FA_DISPOSAL","FA_SCRAP"],
 "1621":["BIOLOGICAL_ASSET"],
 "1622":["BIOLOGICAL_ASSET"],
 "1701":["IA_PURCHASE","RND_EXPENSE"],
 "1702":["IA_AMORTIZATION"],
 "1801":["PREPAID_EXPENSE","AMORTIZATION"],
 "1901":["INVENTORY_COUNT","INVENTORY_LOSS","FA_SCRAP"],
 "2001":["LOAN_DRAWDOWN","LOAN_REPAYMENT","LOAN_INTEREST"],
 "2201":["NOTE_PAYABLE_ISSUED","NOTE_PAYABLE_PAID"],
 "2202":["PURCHASE_INVOICED","PURCHASE_ESTIMATE","PURCHASE_PAYMENT","PURCHASE_RETURN"],
 "2203":["ADVANCE_RECEIPT","ADVANCE_RECOGNIZE"],
 "2211":["PAYROLL_ACCRUAL","PAYROLL_PAYMENT","SOCIAL_INSURANCE","IIT_WITHHOLD","SEVERANCE"],
 "2221":["VAT_ACCRUAL","VAT_PAYMENT","SURCHARGE","STAMP_DUTY","CIT_PROVISION","CIT_ANNUAL","IIT_BUSINESS","OTHER_TAX","IIT_WITHHOLD"],
 "2231":["LOAN_INTEREST"],
 "2232":["PROFIT_APPROPRIATION"],
 "2241":["OTHER_RECEIVABLE_PAYABLE","DEPOSIT_REFUND","SHAREHOLDER_LOAN","PAYROLL_PAYMENT"],
 "2401":["GOVERNMENT_GRANT","AMORTIZATION"],
 "2501":["LOAN_DRAWDOWN","LOAN_REPAYMENT","LOAN_INTEREST"],
 "2701":["LOAN_DRAWDOWN","ADJUSTMENT"],
 "3001":["CAPITAL_CONTRIBUTION","CAPITAL_REDUCTION"],
 "3002":["CAPITAL_CONTRIBUTION","FINANCIAL_ASSET"],
 "3101":["PROFIT_APPROPRIATION"],
 "3103":["PERIOD_CLOSE","YEAR_CLOSE"],
 "3104":["PROFIT_APPROPRIATION","YEAR_CLOSE"],
 "4001":["PRODUCTION_ISSUE","PRODUCTION_COMPLETE","MANUFACTURING_OVERHEAD"],
 "4101":["MANUFACTURING_OVERHEAD","FA_DEPRECIATION","EXPENSE"],
 "4301":["RND_EXPENSE"],
 "4401":["CONSTRUCTION_COST"],
 "4403":["CONSTRUCTION_COST"],
 "5001":["SALE_INVOICED","SALE_UNINVOICED","SALE_RETURN","SALE_DISCOUNT","ADVANCE_RECOGNIZE","SALE_SERVICE_CONFIRM","PLATFORM_SETTLEMENT"],
 "5051":["OTHER_BUSINESS_INCOME","PLATFORM_SETTLEMENT"],
 "5111":["FINANCIAL_ASSET"],
 "5301":["OTHER_INCOME","GOVERNMENT_GRANT","BAD_DEBT"],
 "5401":["INVENTORY_OUT","PRODUCTION_COMPLETE"],
 "5402":["OTHER_BUSINESS_INCOME"],
 "5403":["SURCHARGE","STAMP_DUTY","OTHER_TAX"],
 "5601":["EXPENSE","PLATFORM_FEE","TRAVEL","MANUFACTURING_OVERHEAD"],
 "5602":["EXPENSE","TRAVEL","ENTERTAINMENT","AMORTIZATION","EXPENSE_ACCRUAL","LOW_VALUE","OTHER_TAX","SEVERANCE"],
 "5603":["BANK_FEE","BANK_INTEREST","LOAN_INTEREST"],
 "5711":["OTHER_EXPENSE","BAD_DEBT","FA_DISPOSAL","FA_SCRAP"],
 "5801":["CIT_PROVISION","CIT_ANNUAL","IIT_BUSINESS"],
}

def _validate_templates(accounts: dict, codes: list) -> dict:
    """校验机器模板（scripts/event_specs.py）并返回统计。"""
    import sys
    sys.path.insert(0, str(Path(__file__).parent))
    import event_specs as ES

    spec = ES.SPEC
    assert set(spec) == set(codes), (set(spec) - set(codes), set(codes) - set(spec))
    kinds = {"money", "rate", "qty", "text", "date", "account", "bool", "lines", "json"}
    static = dyn = 0
    bal_legs = 0
    for code, sp in spec.items():
        params = sp["params"]
        for pname, kind in params.items():
            assert kind in kinds, (code, pname, kind)
        if sp.get("dynamic"):
            dyn += 1
            assert not sp.get("legs"), code
            continue
        static += 1
        legs = sp["legs"]
        assert legs, code
        bal_idx = sp.get("bal")
        flagged = [i for i, l in enumerate(legs) if len(l) > 3 and l[3]]
        assert len(flagged) <= 1, (code, flagged)
        if flagged:
            assert bal_idx == flagged[0], (code, bal_idx, flagged)
            bal_legs += 1
        assert bal_idx is None or (
            0 <= bal_idx < len(legs) and bool(legs[bal_idx][3])
        ), (code, bal_idx)
        for leg in legs:
            sub, side = leg[0], leg[1]
            assert side in ("D", "C"), (code, leg)
            assert sub in accounts or sub in params, (code, leg)
            if len(leg) > 4:
                assert leg[4] in accounts, (code, leg)
        for acc in sp.get("accounts", []):
            assert acc in accounts, (code, acc)

    # 66 科目可达性：模板腿 ∪ accounts ∪ 全科目动态事件
    reachable: dict[str, set] = {c: set() for c in accounts}
    for code, sp in spec.items():
        targets = set()
        for leg in sp.get("legs", []):
            targets.add(leg[0])
            if len(leg) > 4:
                targets.add(leg[4])
        targets |= set(sp.get("accounts", []))
        if sp.get("dynamic") and sp.get("accounts") == ES.ALL_ACCOUNTS:
            targets = set(accounts)
        for t in targets:
            if t in reachable:
                reachable[t].add(code)
    missing = {c: sorted(e) for c, e in reachable.items() if not e}
    assert not missing, f"科目无事件可触达：{missing}"
    return {"static": static, "dynamic": dyn, "bal_legs": bal_legs,
            "templates": {c: spec[c] for c in codes}}


def main():
    cat = json.load(open(REPO/"account_catalog_small_enterprise.json", encoding="utf-8"))
    accounts = {a["code"]: a for a in cat["accounts"]}
    codes = [e[0] for e in E]
    assert len(codes) == len(set(codes)), "重复事件码"
    assert set(COVER) == set(accounts), (set(accounts) - set(COVER), set(COVER) - set(accounts))
    for acc, evs in COVER.items():
        for ev in evs:
            assert ev in codes, (acc, ev)
    stats = _validate_templates(accounts, codes)

    L = []
    L.append("# v2.0 事件类型全集（注册表 + 66 科目覆盖矩阵）\n")
    L.append(f"> 内置事件类型 **{len(E)}** 个，覆盖小企业会计准则 **{len(accounts)}** 个科目（覆盖矩阵逐科目核对，无遗漏）。")
    L.append("> 另有「自定义事件（CUSTOM）」由用户自建模板补充，语法与内置模板一致。\n")
    L.append("## 1. 设计原则\n")
    L.append("1. **事件 = 业务语义**（发生了什么），不是会计科目。一个事件可以按明细科目/税率产生多组分录。")
    L.append("2. **每个事件必须知道钱从哪来、到哪去**：金额来源字段（发票行/结算单/工资表/银行流水）+ 分摊结果。")
    L.append("3. **兜底三层**：`ADJUSTMENT`（任意调账）、`REVERSAL`（冲销）、`CUSTOM`（自定义模板）。")
    L.append("4. **可扩展**：`event_type_defs` 表保存内置+自定义类型；自定义类型与内置走同一套校验、测试、追溯。")
    L.append("5. **无遗漏证据**：下表 66 科目每个至少有 1 个事件能触达（测试 `test_event_coverage.py` 强制断言）。\n")
    L.append("## 2. 事件类型注册表\n")
    for g in GROUP_ORDER:
        rows = [e for e in E if e[2] == g]
        if not rows: continue
        L.append(f"### {g}（{len(rows)}）\n")
        L.append("| 代码 | 名称 | 场景 | 借贷模板（借 / 贷） | 必填字段 |")
        L.append("| --- | --- | --- | --- | --- |")
        for code, name, _, scene, tpl, fields in rows:
            L.append(f"| `{code}` | {name} | {scene} | {tpl} | {fields} |")
        L.append("")
    L.append("## 3. 66 科目覆盖矩阵（无遗漏证明）\n")
    L.append("| 科目 | 名称 | 类 | 可触达事件（部分） |")
    L.append("| --- | --- | --- | --- |")
    for code in sorted(accounts):
        a = accounts[code]
        evs = COVER[code]
        L.append(f"| {code} | {a['name']} | {a['class']} | " + "、".join(f"`{x}`" for x in evs) + " |")
    L.append("")
    L.append("## 4. 自定义事件（补充选项）\n")
    L.append("用户遇到内置类型没覆盖的业务时，可在「事件类型 → 新建」里定义模板并保存，与内置同权：\n")
    L.append("```json\n{\n  \"code\": \"CUSTOM_RENT_DEPOSIT\",\n  \"name\": \"商标授权费\",\n  \"base\": \"CUSTOM\",\n  \"legs\": [\n    {\"side\": \"D\", \"account\": \"5602\", \"detail\": \"特许权使用费\", \"amount\": \"amount_minor\"},\n    {\"side\": \"C\", \"account\": \"1002\", \"amount\": \"amount_minor\"}\n  ],\n  \"amount_fields\": [\"amount_minor\"],\n  \"required\": [\"date\", \"amount_minor\", \"counterparty\"],\n  \"tax\": {\"kind\": \"none\"},\n  \"allocation\": {\"mode\": \"single\"},\n  \"version\": 1\n}\n```\n")
    L.append("约束：模板必须过校验器（借贷平衡表达式、科目存在于 66 科目、金额字段非空、版本号递增）；")
    L.append("自定义类型不能改写已有事件，只能新建；改模板生成新版本，旧事件按旧版本回放。\n")
    L.append("## 5. 落地与测试要求（M2）\n")
    L.append("- 每个内置类型：≥ 1 个正向用例 + ≥ 1 个负向用例（缺字段 / 不平衡 / 错科目）。")
    L.append("- `tests/test_event_coverage.py`：断言 66 科目全部被 `COVER` 覆盖、事件码全部有模板、自定义类型校验器生效。")
    L.append("- 每个类型的模板定义落 `event_types_builtin.json`，与本文档同源（由 `scripts/gen_event_catalog.py` 生成，禁止手改两处）。")
    out = REPO/"docs/v2/09-事件类型全集.md"
    out.write_text("\n".join(L) + "\n", encoding="utf-8")
    (REPO/"docs/v2").mkdir(parents=True, exist_ok=True)
    (REPO/"event_types_builtin.json").write_text(json.dumps(
        [dict(code=c, name=n, group=g, scene=s, legs=t, fields=f,
              template=_template_json(stats["templates"][c])) for c, n, g, s, t, f in E],
        ensure_ascii=False, indent=1), encoding="utf-8")
    print("wrote", out, len("\n".join(L)), "chars; events:", len(E), "accounts:", len(accounts))
    print("templates: static", stats["static"], "dynamic", stats["dynamic"],
          "bal_legs", stats["bal_legs"])


def _template_json(sp: dict) -> dict:
    """把机器规格序列化成事件注册表里的 template 键。"""
    out = {"params": dict(sp["params"])}
    if sp.get("dynamic"):
        out["dynamic"] = sp["dynamic"]
    else:
        legs = []
        for leg in sp["legs"]:
            item = {"sub": leg[0], "side": leg[1], "expr": leg[2]}
            if len(leg) > 3 and leg[3]:
                item["bal"] = True
            if len(leg) > 4:
                item["alt"] = leg[4]
            legs.append(item)
        out["legs"] = legs
        if "bal" in sp:
            out["bal"] = sp["bal"]
    if sp.get("accounts"):
        out["accounts"] = list(sp["accounts"])
    return out

if __name__ == "__main__":
    main()
