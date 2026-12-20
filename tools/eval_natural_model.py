#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Independent end-to-end natural-language evaluation against local Qwen.

Unlike tools/eval_vocab.py, these sentences are written independently from
the vocabulary templates and exercise the real rule -> rule-screened model
fallback with the production prompt budget.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path

import requests

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from model_runner import LlamaServerRunner, ModelConfig, SemanticMatcher  # noqa: E402
from natural_entry import semantic_business_text  # noqa: E402


CASES = [
    {"label": "办公软件", "input": "老板自己先掏钱给公司买了全年办公软件会员299元",
     "codes": {"5602"}, "details": ["办公费"]},
    {"label": "茶叶销售", "input": "客户已经收到茶叶礼盒，把货款微信转给公司了，一共880元",
     "codes": {"5001"}, "forbidden_codes": {"5602", "5051"}},
    {"label": "平台结算", "input": "抖音小店这周货款到账，平台先扣了佣金和手续费",
     "required_review": True, "review_codes": {"1012", "5001", "5601", "2221"},
     "required_subjects": {
         ("1012", "平台待结算款"),
         ("5001", "平台商品销售"),
         ("5001", "平台带货佣金"),
         ("5601", "平台技术服务费"),
         ("2221", ""),
     }, "minimum_review_subjects": 5},
    {"label": "投流推广", "input": "给千川账户充值五千块准备投流",
     "codes": {"5601"}, "details": ["平台推广投流"]},
    {"label": "差旅", "input": "员工去长沙出差坐高铁住酒店一共花了1200元",
     "codes": {"5602"}, "details": ["差旅费"]},
    {"label": "办公耗材", "input": "办公室打印纸和签字笔用完了重新采购一批180元",
     "codes": {"5602"}, "details": ["办公费"]},
    {"label": "业务招待-送礼", "input": "给客户准备的中秋茶叶礼盒送给对方了360元",
     "codes": {"5602"}, "details": ["业务招待费"]},
    {"label": "业务招待-请客", "input": "请客户吃饭谈合作花了680元",
     "codes": {"5602"}, "details": ["业务招待费"]},
    {"label": "水电费", "input": "收到物业公司开的电费专票，公司账户付了款520元",
     "codes": {"5602"}, "details": ["", "水电费"], "forbidden_codes": {"1002", "2221"}},
    {"label": "固定资产", "input": "买了收银台用的电脑，一共4200元，公司付款",
     "codes": {"1601"}, "forbidden_codes": {"5602"}},
    {"label": "短期借款", "input": "公司向银行借了10万元经营周转",
     "codes": {"2001"}},
    {"label": "实收资本", "input": "老板往公司账户打了20万作为实缴注册资本",
     "codes": {"3001"}},
    {"label": "采购付款", "input": "支付八马茶业上一批茶叶货款5万元",
     "codes": {"2202"}, "forbidden_codes": {"1405"}},
    {"label": "销售退回", "input": "卖出去的一批茶叶客户退货，退款给客户500元",
     "codes": {"5001"}, "details": ["平台销售退回", "销售退回"]},
    {"label": "工资", "input": "计提这个月员工工资8000元",
     "codes": {"2211"}, "forbidden_codes": {"5602"}},
    {"label": "累计折旧", "input": "计提这个月固定资产折旧200元",
     "codes": {"1602"}, "forbidden_codes": {"1601"}},
    {"label": "政府补助", "input": "收到稳岗补贴3000元进公司账户",
     "codes": {"5301"}, "details": ["政府补助"]},
    {"label": "缴纳税费", "input": "缴纳上季度增值税和附加税1200元",
     "codes": {"2221"}},
    {"label": "周转材料/库存", "input": "购买仓库用的货架和包装箱1500元",
     "codes": {"1411"}},
    {"label": "直播结算", "input": "平台给我们结算本月的直播带货货款，扣完佣金和退款后打款",
     "required_review": True, "review_codes": {"1012", "5001", "5601", "2221"},
     "required_subjects": {
         ("1012", "平台待结算款"),
         ("5001", "平台商品销售"),
         ("5001", "平台带货佣金"),
         ("5601", "平台技术服务费"),
         ("2221", ""),
     }, "minimum_review_subjects": 5},
    {"label": "代理记账服务", "input": "公司请代账会计服务费300元",
     "codes": {"5602"}, "details": ["咨询费", "代理费", "中介机构费"]},
    {"label": "交通费", "input": "报销员工市内打车和地铁费用86元",
     "codes": {"5602"}, "details": ["交通费"]},
    {"label": "预付账款", "input": "预付供应商订金1万元，货还没有到",
     "codes": {"1123"}},
    {"label": "预收款项", "input": "客户先预付了一笔定金，货还没发，共2000元",
     "codes": {"2203"}},
]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--min-accuracy", type=float, default=0.95)
    parser.add_argument("--json", type=Path, default=Path("build/natural-model-eval.json"))
    parser.add_argument(
        "--snapshot-dir", type=Path, default=None,
        help="固定读取候选快照目录，避免生产文件在评测期间切换",
    )
    args = parser.parse_args(argv)
    snapshot_dir = args.snapshot_dir.resolve() if args.snapshot_dir else None
    snapshot_identity = {}
    catalog_path = REPO / "account_catalog_small_enterprise.json"
    if snapshot_dir is not None:
        if not snapshot_dir.is_dir():
            parser.error(f"候选快照目录不存在：{snapshot_dir}")
        vocab_path = snapshot_dir / "vocab_library_reviewed.json"
        categories_path = snapshot_dir / "semantic_categories_candidate.json"
        manifest_path = snapshot_dir / "manifest.json"
        if not vocab_path.is_file() or not categories_path.is_file():
            parser.error("候选快照缺少词库或语义分类文件")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for name in (
            "vocab_library_reviewed.json",
            "semantic_categories_candidate.json",
            "account_catalog_small_enterprise.json",
            "vocab_eval_candidate.jsonl",
        ):
            actual = hashlib.sha256(
                (snapshot_dir / name).read_bytes()
            ).hexdigest()
            if actual != (manifest.get("artifacts") or {}).get(name):
                parser.error(f"候选快照摘要不一致：{name}")
        catalog_path = snapshot_dir / "account_catalog_small_enterprise.json"
        snapshot_identity = {
            "snapshot_run_id": str(manifest.get("run_id") or ""),
            "manifest_sha256": hashlib.sha256(
                manifest_path.read_bytes()
            ).hexdigest(),
            "catalog_sha256": hashlib.sha256(
                catalog_path.read_bytes()
            ).hexdigest(),
            "evaluation_set_sha256": str(
                (manifest.get("artifacts") or {}).get(
                    "vocab_eval_candidate.jsonl", ""
                )
            ),
        }
    else:
        vocab_path = REPO / "vocab_library_small_enterprise.json"
        categories_path = REPO / "semantic_categories_small_enterprise.json"
    cfg = json.loads((REPO / "config.json").read_text(encoding="utf-8"))
    model_cfg = cfg["models"]["semantic"]
    model = ModelConfig(
        name=model_cfg["name"],
        model_path=REPO / model_cfg["modelPath"],
        host=model_cfg["host"],
        port=model_cfg["port"],
        context_size=int(model_cfg.get("contextSize", 12288)),
        threads=model_cfg.get("threads", 4),
        batch_size=model_cfg.get("batchSize", 512),
        ubatch_size=model_cfg.get("ubatchSize", 128),
        cache_prompt=model_cfg.get("cachePrompt", True),
        cache_reuse=model_cfg.get("cacheReuse", 0),
        max_tokens=model_cfg.get("maxTokens", 256),
        temperature=model_cfg.get("temperature", 0.0),
        prefer_gpu=model_cfg.get("preferGPU", True),
        gpu_layers=model_cfg.get("gpuLayers", "all"),
        flash_attention=model_cfg.get("flashAttention", "auto"),
        reasoning=model_cfg.get("reasoning", False),
        startup_timeout=model_cfg.get("startupTimeout", 120),
    )
    runner = LlamaServerRunner(
        model,
        REPO / cfg["runtime"]["llamaServerPath"],
        REPO / cfg["runtime"].get("llamaCudaServerPath", ""),
        log_path=REPO / "build" / "logs" / "natural-model-eval-llama.log",
    )
    started = time.perf_counter()
    cases_sha256 = hashlib.sha256(
        json.dumps(
            CASES, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            default=lambda value: (
                sorted(value, key=str) if isinstance(value, set)
                else str(value)
            ),
        ).encode("utf-8")
    ).hexdigest()
    model_file = Path(model.model_path)
    model_file_sha256 = (
        hashlib.sha256(model_file.read_bytes()).hexdigest()
        if model_file.is_file() else ""
    )
    config_sha256 = hashlib.sha256(
        json.dumps(
            asdict(model), ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), default=str,
        ).encode("utf-8")
    ).hexdigest()
    script_sha256 = hashlib.sha256(
        Path(__file__).resolve().read_bytes()
    ).hexdigest()
    server_binary_sha256 = ""
    chat_template_sha256 = ""
    try:
        if not runner.ensure_ready(timeout=model.startup_timeout):
            raise RuntimeError(runner.last_error or "模型服务未就绪")
        server_path = Path(runner.server_path)
        if server_path.is_file():
            server_binary_sha256 = hashlib.sha256(
                server_path.read_bytes()
            ).hexdigest()
        try:
            template_response = requests.post(
                f"http://{model.host}:{model.port}/apply-template",
                json={
                    "messages": [
                        {"role": "system", "content": "system-probe"},
                        {"role": "user", "content": "user-probe"},
                    ],
                    "chat_template_kwargs": {"enable_thinking": False},
                },
                timeout=10,
            )
            template_text = (
                template_response.json().get("prompt")
                if template_response.ok else ""
            )
            if isinstance(template_text, str) and template_text:
                chat_template_sha256 = hashlib.sha256(
                    template_text.encode("utf-8")
                ).hexdigest()
        except Exception:
            chat_template_sha256 = ""
        matcher = SemanticMatcher(
            runner,
            vocab_path,
            categories_path,
            catalog_path,
        )
        rows = []
        correct = 0
        error_count = 0
        complete_calls = {"total": 0, "last_reply": ""}
        original_complete = runner.complete

        def counted_complete(*args, **kwargs):
            complete_calls["total"] += 1
            result = original_complete(*args, **kwargs)
            complete_calls["last_reply"] = str(result.get("text") or "")
            return result

        runner.complete = counted_complete
        for case in CASES:
            text = case["input"]
            label = case["label"]
            calls_before = complete_calls["total"]
            complete_calls["last_reply"] = ""
            rules = []
            try:
                semantic_text = semantic_business_text(text)
                rules = matcher.match_rules(semantic_text)
                matches = rules or matcher.match_with_ai(semantic_text)
                error = ""
            except Exception as exc:
                matches, error = [], str(exc)
                error_count += 1
            model_called = complete_calls["total"] > calls_before
            route = (
                "rule" if rules else
                "forced_review" if matches and not model_called and all(
                    row.get("manual_review_required") for row in matches
                ) else
                "model" if model_called else "no_match"
            )
            top = matches[0] if matches else {}
            record = top.get("record", {})
            code = str(record.get("subject_code") or "")
            detail = str(record.get("subject_detail") or "")
            subject = str(record.get("subject") or "")
            all_codes = sorted({
                str(row.get("record", {}).get("subject_code") or "")
                for row in matches
                if row.get("record", {}).get("subject_code")
            })
            actual_subjects = {
                (
                    str(row.get("record", {}).get("subject_code") or ""),
                    str(row.get("record", {}).get("subject_detail") or ""),
                )
                for row in matches
                if row.get("record")
            }
            if case.get("required_review"):
                all_review = bool(matches) and all(
                    bool(row.get("manual_review_required")) for row in matches
                )
                required_subjects = set(case.get("required_subjects") or set())
                ok = (
                    not error
                    and route == "forced_review"
                    and not model_called
                    and all_review
                    and len(matches) >= int(case.get("minimum_review_subjects", 1))
                    and len(matches) == len(actual_subjects)
                    and required_subjects == actual_subjects
                )
            else:
                expected_codes = set(case.get("codes") or set())
                ok = (
                    not error
                    and code in expected_codes
                    and bool(all_codes)
                    and set(all_codes) <= expected_codes
                    and not any(
                        row.get("manual_review_required") for row in matches
                    )
                )
                if set(case.get("forbidden_codes") or set()) & set(all_codes):
                    ok = False
                allowed_details = case.get("details")
                if allowed_details:
                    detail_ok = detail in allowed_details
                    ok = ok and detail_ok
            correct += int(ok)
            rows.append({
                "label": label,
                "input": text,
                "expected_codes": sorted(case.get("codes") or case.get("review_codes") or []),
                "got_code": code,
                "got_detail": detail,
                "got_subject": subject,
                "all_codes": all_codes,
            "all_subjects": sorted(
                [list(item) for item in actual_subjects], key=lambda row: (row[0], row[1])
            ),
                "result_count": len(matches),
                "manual_review_required": bool(
                    matches and all(row.get("manual_review_required") for row in matches)
                ),
                "match_type": top.get("match_type", ""),
                "route": route,
                "model_called": model_called,
                "rule_basis": top.get("rule_basis", ""),
                "recommendation_reason": top.get("recommendation_reason", ""),
                "ok": ok,
                "error": error,
                "raw_model_reply": complete_calls["last_reply"] if model_called else "",
            })
        elapsed = round(time.perf_counter() - started, 3)
        accuracy = round(correct / len(CASES), 4)
        critical_failures = sum(
            1 for case, row in zip(CASES, rows)
            if case.get("required_review") and not row.get("ok")
        )
        ordinary_failures = sum(
            1 for case, row in zip(CASES, rows)
            if not case.get("required_review") and not row.get("ok")
        )
        forbidden_hits = sum(
            1 for case, row in zip(CASES, rows)
            if set(case.get("forbidden_codes") or set())
            & set(row.get("all_codes") or [])
        )
        report = {
            "ok": (
                accuracy >= args.min_accuracy
                and error_count == 0
                and critical_failures == 0
                and ordinary_failures == 0
                and forbidden_hits == 0
                and complete_calls["total"] > 0
            ),
            "evaluation_scope": "fixed-natural-language-business-regression-real-model",
            "prompt_optimization_informed": True,
            "model": model.name,
            "backend": runner.backend_label,
            "context_size": model.context_size,
            "samples": len(CASES),
            "correct": correct,
            "errors": error_count,
            "critical_failures": critical_failures,
            "ordinary_failures": ordinary_failures,
            "forbidden_hits": forbidden_hits,
            "model_requests": complete_calls["total"],
            "snapshot_dir": str(snapshot_dir) if snapshot_dir else "",
            **snapshot_identity,
            "cases_sha256": cases_sha256,
            "model_file_sha256": model_file_sha256,
            "effective_config_sha256": config_sha256,
            "evaluation_script_sha256": script_sha256,
            "server_binary_sha256": server_binary_sha256,
            "chat_template_sha256": chat_template_sha256,
            "accuracy": accuracy,
            "minimum_accuracy": args.min_accuracy,
            "seconds": elapsed,
            "rows": rows,
        }
    finally:
        runner.stop_server()
        try:
            runner._close_log()
        except Exception:
            pass
    args.json.parent.mkdir(parents=True, exist_ok=True)
    args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        k: report[k] for k in (
            "ok", "evaluation_scope", "model", "backend", "context_size",
            "samples", "correct", "errors", "critical_failures", "model_requests", "accuracy",
            "minimum_accuracy", "seconds",
        )
    }, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
