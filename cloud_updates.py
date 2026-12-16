#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Cloud-assisted policy, legal-reference and vocabulary update workflow.

The cloud endpoint only produces a candidate. Validation, human confirmation,
application, rollback and audit are all local and deterministic.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from xml.etree import ElementTree
from pathlib import Path
from typing import Any, Dict, List, Optional

from ledger import Ledger, _canonical, ulid
from policy_cloud import (
    CloudPolicyError,
    build_candidate as build_policy_candidate,
    llm_candidate as request_policy_candidate,
    validate_candidate as validate_policy_candidate,
)
from policy_pack import PolicyPackStore, pack_sha256


KINDS = ("policy", "law", "vocabulary")
STATES = ("PENDING", "APPLIED", "REJECTED", "ROLLED_BACK")
DEFAULT_BASE_URL = "http://127.0.0.1:8010/v1"
DEFAULT_MODEL = "hermes-current"
AUDIT_ZERO = "0" * 64


class CloudUpdateError(ValueError):
    """A cloud suggestion is invalid, unreachable, or cannot be applied."""


def extract_update_source(path: Path | str, *, max_bytes: int = 20 * 1024 * 1024) -> dict:
    """Extract local text from a legal/policy file before any network upload."""
    source = Path(path)
    if not source.is_file():
        raise CloudUpdateError(f"文件不存在：{source}")
    size = source.stat().st_size
    if size > max_bytes:
        raise CloudUpdateError(f"文件超过 {max_bytes // (1024 * 1024)} MB")
    suffix = source.suffix.lower()
    if suffix in {".txt", ".md", ".csv", ".json", ".xml", ".html", ".htm"}:
        raw = source.read_bytes()
        for encoding in ("utf-8-sig", "gb18030"):
            try:
                text = raw.decode(encoding)
                break
            except UnicodeDecodeError:
                text = ""
        if not text:
            raise CloudUpdateError("文本文件编码无法识别")
    elif suffix == ".docx":
        with zipfile.ZipFile(source) as archive:
            xml = archive.read("word/document.xml")
        root = ElementTree.fromstring(xml)
        text = "\n".join(
            "".join(node.itertext())
            for node in root.iter()
            if node.tag.endswith("}p")
        )
    elif suffix == ".xlsx":
        from openpyxl import load_workbook

        workbook = load_workbook(source, read_only=True, data_only=True)
        rows = []
        try:
            for sheet in workbook.worksheets:
                rows.append(f"[{sheet.title}]")
                for row in sheet.iter_rows(values_only=True):
                    values = [str(value) for value in row if value not in (None, "")]
                    if values:
                        rows.append("\t".join(values))
        finally:
            workbook.close()
        text = "\n".join(rows)
    elif suffix == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError as exc:
            raise CloudUpdateError(
                "读取 PDF 需要 pypdf，请安装 requirements.txt 后重试"
            ) from exc
        reader = PdfReader(str(source))
        text = "\n".join((page.extract_text() or "") for page in reader.pages)
    else:
        raise CloudUpdateError(
            f"暂不支持该文件类型：{suffix or '无扩展名'}"
        )
    text = re.sub(r"[ \t]+", " ", text).strip()
    if len(text) < 20:
        raise CloudUpdateError("文件没有提取到足够的正文")
    return {
        "path": str(source),
        "name": source.name,
        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "size": size,
        "text": text,
    }


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _date(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return dt.date.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise CloudUpdateError(f"日期格式应为 YYYY-MM-DD：{text}") from exc


def _official_url(value: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(str(value or "").strip())
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and (host == "gov.cn" or host.endswith(".gov.cn"))
    )


def _validate_evidence(evidence: Any, *, require_change_file: bool = False) -> list[str]:
    errors = []
    if not isinstance(evidence, list) or not evidence:
        return ["evidence 至少需要一条证据"]
    for index, row in enumerate(evidence):
        if not isinstance(row, dict):
            errors.append(f"evidence[{index}] 不是对象")
            continue
        allowed = {"doc_no", "title", "date", "source_url", "quote"}
        unknown = set(row) - allowed
        if unknown:
            errors.append(f"evidence[{index}] 含未知字段：{sorted(unknown)}")
        for field in ("doc_no", "title", "date", "source_url"):
            if not str(row.get(field) or "").strip():
                errors.append(f"evidence[{index}] 缺 {field}")
        if row.get("date"):
            try:
                _date(row["date"])
            except CloudUpdateError as exc:
                errors.append(f"evidence[{index}] {exc}")
        if row.get("source_url") and not _official_url(str(row["source_url"])):
            errors.append(
                f"evidence[{index}] source_url 必须是 https 的 .gov.cn 官方地址"
            )
    if require_change_file:
        # The parser itself does not need a file marker; keeping this hook makes
        # it explicit when a future policy type requires an attachment.
        pass
    return errors


def _normalize_terms(value: Any) -> list[str]:
    if isinstance(value, (list, tuple, set)):
        chunks = [str(item).strip() for item in value]
    else:
        chunks = re.split(r"[、,，;；\r\n]+", str(value or ""))
    result = []
    seen = set()
    for item in chunks:
        term = item.strip()
        key = term.casefold()
        if term and key not in seen:
            result.append(term)
            seen.add(key)
    return result


def _json_load(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _vocab_records(doc: Any) -> list[dict]:
    if isinstance(doc, dict):
        rows = doc.get("科目", doc.get("accounts", []))
    else:
        rows = doc
    return [dict(row) for row in rows if isinstance(row, dict)]


def _compact_vocab_snapshot(vocab_path: Optional[Path]) -> list[dict]:
    if not vocab_path:
        return []
    try:
        rows = _vocab_records(_json_load(Path(vocab_path), []))
    except Exception:
        return []
    return [{
        "record_id": row.get("id"),
        "input": str(row.get("input") or ""),
        "subject_code": str(row.get("subject_code") or ""),
        "subject_detail": str(row.get("subject_detail") or ""),
        "layer2_count": len(_normalize_terms(row.get("layer2"))),
        "layer3_count": len(_normalize_terms(row.get("layer3"))),
    } for row in rows]


def _legal_snapshot(ledger: Ledger) -> list[dict]:
    try:
        rows = ledger.db.execute(
            "SELECT reference_id, doc_no, title, authority, category, issued_at, "
            "effective_from, expires, url, summary, status, version "
            "FROM legal_references ORDER BY reference_id"
        ).fetchall()
        return [dict(row) for row in rows]
    except Exception:
        return []


def _policy_snapshot(ledger: Ledger) -> list[dict]:
    try:
        rows = ledger.db.execute(
            "SELECT rule_id, version, kind, effective_from, effective_to, status, "
            "body_json, pack_id FROM rules ORDER BY rule_id, version DESC"
        ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            try:
                item["body"] = json.loads(item.pop("body_json") or "{}")
            except (TypeError, json.JSONDecodeError):
                item["body"] = {}
            out.append(item)
        return out
    except Exception:
        return []


def _cloud_user_prompt(kind: str, source_text: str, snapshot: Any) -> str:
    if kind == "law":
        schema = {
            "title": "str",
            "summary": "str",
            "changes": [{
                "operation": "upsert|retire",
                "reference_id": "str",
                "doc_no": "str",
                "title": "str",
                "authority": "str",
                "category": "law|regulation|policy",
                "issued_at": "YYYY-MM-DD",
                "effective_from": "YYYY-MM-DD",
                "expires": "YYYY-MM-DD|empty",
                "url": "https://*.gov.cn/...",
                "summary": "str",
            }],
            "evidence": [{
                "doc_no": "str", "title": "str", "date": "YYYY-MM-DD",
                "source_url": "https://*.gov.cn/...", "quote": "str",
            }],
        }
        instruction = (
            "根据现行记录和用户提供的官方原文，提出法律法规/政策依据的更新建议。"
            "每条变更必须有同一文号的官方证据；无法确认就返回空 changes。"
        )
    else:
        schema = {
            "title": "str",
            "summary": "str",
            "changes": [{
                "record_id": 1,
                "operation": "append|replace",
                "layer2_add": ["书面同义词"],
                "layer3_add": ["口语词或场景短语"],
                "layer2_remove": [],
                "layer3_remove": [],
                "reason": "str",
            }],
            "evidence": [{
                "doc_no": "str", "title": "str", "date": "YYYY-MM-DD",
                "source_url": "https://*.gov.cn/...", "quote": "str",
            }],
        }
        instruction = (
            "根据官方原文和现有词库，为指定 record_id 补充更精确的书面同义词或"
            "口语表达。不得改变会计科目归属，不得把一个词复制给多个记录。"
            "无法确认就返回空 changes。"
        )
    return (
        f"任务类型：{kind}\n{instruction}\n"
        f"严格输出 JSON，结构：{json.dumps(schema, ensure_ascii=False)}\n"
        f"当前本地记录：{json.dumps(snapshot, ensure_ascii=False)[:28000]}\n"
        f"用户提供的原文：\n{(source_text or '')[:16000]}"
    )


def _chat_json(payload: dict, *, base_url: str, api_key: str,
               timeout: float = 120.0) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=data, headers=headers, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read(1000).decode("utf-8", "replace")
        exc.close()
        raise CloudUpdateError(f"云端 API 返回 {exc.code}：{detail}") from exc
    except urllib.error.URLError as exc:
        raise CloudUpdateError(f"云端 API 不可达：{exc.reason}") from exc
    except Exception as exc:
        raise CloudUpdateError(f"云端 API 请求失败：{exc}") from exc
    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise CloudUpdateError(
            f"云端响应缺 choices：{json.dumps(body, ensure_ascii=False)[:300]}"
        ) from exc
    text = str(content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text.strip())
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise CloudUpdateError(f"云端输出不是 JSON 对象：{text[:200]}")
    try:
        parsed = json.loads(text[start:end + 1])
    except json.JSONDecodeError as exc:
        raise CloudUpdateError(f"云端 JSON 解析失败：{exc}") from exc
    if not isinstance(parsed, dict):
        raise CloudUpdateError("云端输出必须是 JSON 对象")
    return {
        "json": parsed,
        "model": body.get("model") or payload.get("model"),
        "usage": body.get("usage") or {},
    }


def check_cloud_api(base_url: str = DEFAULT_BASE_URL, *, api_key: str = "",
                    timeout: float = 20.0) -> dict:
    headers = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(
        str(base_url).rstrip("/") + "/models",
        headers=headers,
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    models = [
        str(item.get("id"))
        for item in body.get("data", [])
        if isinstance(item, dict) and item.get("id")
    ]
    return {"ok": True, "models": models}


def request_cloud_suggestion(
    kind: str,
    *,
    source_text: str = "",
    ledger: Optional[Ledger] = None,
    vocab_path: Optional[Path | str] = None,
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    api_key: str = "",
    timeout: float = 120.0,
) -> dict:
    if kind not in KINDS:
        raise CloudUpdateError(f"未知建议类型：{kind}")
    if kind == "policy":
        response = request_policy_candidate(
            source_text or "",
            model=model,
            base_url=base_url,
            api_key=api_key,
            timeout=timeout,
        )
        if response.get("error"):
            raise CloudUpdateError(response["error"])
        return response
    snapshot: Any
    if kind == "law":
        snapshot = _legal_snapshot(ledger) if ledger is not None else []
    else:
        snapshot = _compact_vocab_snapshot(
            Path(vocab_path) if vocab_path else None
        )
    system = (
        "你是企业会计政策、法律法规和自然语言词库维护助手。"
        "只输出一个 JSON 对象，不输出 Markdown；不得编造文号、日期或 URL。"
    )
    payload = {
        "model": model,
        "temperature": 0,
        "enable_thinking": False,
        "messages": [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": _cloud_user_prompt(kind, source_text, snapshot),
            },
        ],
        "chat_template_kwargs": {"enable_thinking": False},
    }
    return _chat_json(
        payload,
        base_url=base_url,
        api_key=api_key,
        timeout=timeout,
    )


def _policy_candidate(
    raw: Any,
    *,
    source_text: str,
    model: str,
) -> tuple[dict, dict, dict]:
    payload = raw.get("pack") if isinstance(raw, dict) and "pack" in raw else raw
    if not isinstance(payload, dict):
        raise CloudUpdateError("云端政策候选不是对象")
    result = build_policy_candidate(
        source_text,
        llm={"pack": payload},
        source="cloud-api",
    )
    errors = list(result.get("errors") or [])
    if result.get("used") != "llm":
        errors.append("云端政策包未通过强校验")
    errors.extend(validate_policy_candidate(result.get("pack") or {}))
    basis = (result.get("pack") or {}).get("basis") or []
    if not basis or not all(_official_url(str(item.get("url") or ""))
                            for item in basis if isinstance(item, dict)):
        errors.append("政策依据必须包含 https 的 .gov.cn 官方 URL")
    if errors:
        raise CloudUpdateError("政策候选校验失败：" + "；".join(dict.fromkeys(errors)))
    pack = result["pack"]
    pack["sha256"] = pack_sha256(pack)
    title = (pack.get("basis") or [{}])[0].get("title") or pack["pack_id"]
    summary = "；".join(
        f"{rule['rule_id']}={rule['body'].get('rate', rule['body'].get('threshold', '已配置'))}"
        for rule in pack.get("rules", [])
    )
    normalized = {"pack": pack}
    context = {
        "title": str(title),
        "summary": summary,
        "evidence": pack.get("basis") or [],
        "model": model,
    }
    return normalized, {
        "confidence": "human-reviewed",
        "source_text_sha256": hashlib.sha256(
            (source_text or "").encode("utf-8")
        ).hexdigest(),
    }, context


def _law_candidate(raw: Any) -> tuple[dict, dict, dict]:
    if not isinstance(raw, dict):
        raise CloudUpdateError("法律候选不是对象")
    allowed_top = {"title", "summary", "changes", "evidence"}
    unknown = set(raw) - allowed_top
    errors = []
    if unknown:
        errors.append(f"未知顶层字段：{sorted(unknown)}")
    evidence = raw.get("evidence")
    errors.extend(_validate_evidence(evidence))
    evidence_docs = {
        str(item.get("doc_no") or "").strip()
        for item in (evidence or []) if isinstance(item, dict)
    }
    allowed_change = {
        "operation", "reference_id", "doc_no", "title", "authority",
        "category", "issued_at", "effective_from", "expires", "url", "summary",
    }
    changes = raw.get("changes")
    if not isinstance(changes, list) or not changes:
        errors.append("changes 至少需要一条法律/法规更新")
        changes = []
    normalized_changes = []
    seen_refs = set()
    for index, change in enumerate(changes):
        if not isinstance(change, dict):
            errors.append(f"changes[{index}] 不是对象")
            continue
        bad = set(change) - allowed_change
        if bad:
            errors.append(f"changes[{index}] 含未知字段：{sorted(bad)}")
        operation = str(change.get("operation") or "upsert")
        if operation not in {"upsert", "retire"}:
            errors.append(f"changes[{index}] operation 只能是 upsert/retire")
        doc_no = str(change.get("doc_no") or "").strip()
        if not doc_no:
            errors.append(f"changes[{index}] 缺 doc_no")
        elif doc_no not in evidence_docs:
            errors.append(f"changes[{index}] doc_no 没有对应 evidence")
        reference_id = str(change.get("reference_id") or "").strip()
        if not reference_id:
            reference_id = "legal-" + hashlib.sha256(doc_no.encode()).hexdigest()[:12]
        if reference_id in seen_refs:
            errors.append(f"changes[{index}] reference_id 重复")
        seen_refs.add(reference_id)
        item = {key: str(change.get(key) or "").strip() for key in allowed_change}
        item.update(operation=operation, reference_id=reference_id)
        if not item.get("title"):
            errors.append(f"changes[{index}] 缺 title")
        if operation == "upsert":
            if not item.get("url") or not _official_url(item["url"]):
                errors.append(f"changes[{index}] url 必须是官方 .gov.cn 地址")
            for field in ("issued_at", "effective_from"):
                if not item.get(field):
                    errors.append(f"changes[{index}] 缺 {field}")
                else:
                    try:
                        item[field] = _date(item[field])
                    except CloudUpdateError as exc:
                        errors.append(f"changes[{index}] {exc}")
            if item.get("expires"):
                try:
                    item["expires"] = _date(item["expires"])
                except CloudUpdateError as exc:
                    errors.append(f"changes[{index}] {exc}")
            item["status"] = "ACTIVE"
        else:
            item["status"] = "RETIRED"
        normalized_changes.append(item)
    if errors:
        raise CloudUpdateError("法律候选校验失败：" + "；".join(errors))
    normalized = {
        "title": str(raw.get("title") or "法律法规更新"),
        "summary": str(raw.get("summary") or ""),
        "changes": normalized_changes,
        "evidence": evidence,
    }
    return normalized, {"confidence": "human-reviewed"}, normalized


def _vocab_candidate(raw: Any, vocab_path: Path) -> tuple[dict, dict, dict]:
    if not isinstance(raw, dict):
        raise CloudUpdateError("词条候选不是对象")
    allowed_top = {"title", "summary", "changes", "evidence"}
    unknown = set(raw) - allowed_top
    errors = []
    if unknown:
        errors.append(f"未知顶层字段：{sorted(unknown)}")
    evidence = raw.get("evidence")
    errors.extend(_validate_evidence(evidence))
    doc = _json_load(vocab_path, [])
    records = _vocab_records(doc)
    by_id = {str(row.get("id")): row for row in records}
    owners: Dict[str, set[str]] = {}
    for row in records:
        rid = str(row.get("id"))
        for term in _normalize_terms(row.get("layer2")) + _normalize_terms(row.get("layer3")):
            owners.setdefault(term.casefold(), set()).add(rid)

    changes = raw.get("changes")
    if not isinstance(changes, list) or not changes:
        errors.append("changes 至少需要一条词条更新")
        changes = []
    normalized_changes = []
    before_rows = []
    after_rows = []
    seen_ids = set()
    for index, change in enumerate(changes):
        if not isinstance(change, dict):
            errors.append(f"changes[{index}] 不是对象")
            continue
        allowed_change = {
            "record_id", "operation", "layer2_add", "layer3_add",
            "layer2_remove", "layer3_remove", "reason",
        }
        bad = set(change) - allowed_change
        if bad:
            errors.append(f"changes[{index}] 含未知字段：{sorted(bad)}")
        rid = str(change.get("record_id") or "")
        if rid not in by_id:
            errors.append(f"changes[{index}] record_id 不存在：{rid}")
            continue
        if rid in seen_ids:
            errors.append(f"changes[{index}] record_id 重复：{rid}")
            continue
        seen_ids.add(rid)
        operation = str(change.get("operation") or "append")
        if operation not in {"append", "replace"}:
            errors.append(f"changes[{index}] operation 只能是 append/replace")
        source_record = by_id[rid]
        before = {
            "id": source_record.get("id"),
            "layer2": _normalize_terms(source_record.get("layer2")),
            "layer3": _normalize_terms(source_record.get("layer3")),
            "version": source_record.get("version", 2),
        }
        layer2 = list(before["layer2"])
        layer3 = list(before["layer3"])
        if operation == "replace":
            supplied_l2 = _normalize_terms(change.get("layer2_add"))
            supplied_l3 = _normalize_terms(change.get("layer3_add"))
            if not supplied_l2 and not supplied_l3:
                errors.append(f"changes[{index}] replace 至少需要 layer2_add 或 layer3_add")
            layer2, layer3 = list(supplied_l2), list(supplied_l3)
        else:
            for field, target in (("layer2_add", layer2), ("layer3_add", layer3)):
                for term in _normalize_terms(change.get(field)):
                    if len(term) < 2 or len(term) > 60:
                        errors.append(f"changes[{index}] 词条长度不合法：{term}")
                        continue
                    owner_ids = owners.get(term.casefold(), set())
                    other_owners = owner_ids - {rid}
                    if other_owners:
                        errors.append(
                            f"changes[{index}] 词条“{term}”已属于其他记录：{sorted(other_owners)}"
                        )
                    if term.casefold() not in {item.casefold() for item in target}:
                        target.append(term)
            for field, target in (("layer2_remove", layer2), ("layer3_remove", layer3)):
                remove_keys = {item.casefold() for item in _normalize_terms(change.get(field))}
                target[:] = [item for item in target if item.casefold() not in remove_keys]
        if layer2 == before["layer2"] and layer3 == before["layer3"]:
            errors.append(f"changes[{index}] 没有产生实际变化")
        after = {
            "id": source_record.get("id"),
            "layer2": layer2,
            "layer3": layer3,
            "version": int(before["version"] or 2) + 1,
        }
        normalized_changes.append({
            "record_id": rid,
            "operation": operation,
            "layer2": layer2,
            "layer3": layer3,
            "reason": str(change.get("reason") or ""),
        })
        before_rows.append(before)
        after_rows.append(after)
    if errors:
        raise CloudUpdateError("词条候选校验失败：" + "；".join(errors))
    normalized = {
        "title": str(raw.get("title") or "语义词条更新"),
        "summary": str(raw.get("summary") or ""),
        "changes": normalized_changes,
        "evidence": evidence,
    }
    context = {
        "title": normalized["title"],
        "summary": normalized["summary"],
        "evidence": evidence,
        "before": before_rows,
        "after": after_rows,
    }
    return normalized, {"confidence": "human-reviewed"}, context


class CloudUpdateStore:
    def __init__(
        self,
        ledger: Ledger,
        *,
        vocab_path: Path | str,
        finance_store: Any = None,
    ):
        self.ledger = ledger
        self.vocab_path = Path(vocab_path)
        self.finance_store = finance_store

    def _audit(self, candidate_id: str, action: str, actor: str, detail: dict):
        previous = self.ledger.db.execute(
            "SELECT hash FROM cloud_update_audit ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        prev_hash = previous["hash"] if previous else AUDIT_ZERO
        at = _now()
        audit_id = "CUA-" + ulid()[:16]
        body = {
            "candidate_id": candidate_id,
            "action": action,
            "actor": actor,
            "at": at,
            "detail": detail,
            "prev_hash": prev_hash,
        }
        digest = hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()
        self.ledger.db.execute(
            "INSERT INTO cloud_update_audit(audit_id,candidate_id,action,actor,at,"
            "detail_json,prev_hash,hash) VALUES(?,?,?,?,?,?,?,?)",
            (audit_id, candidate_id, action, actor, at,
             json.dumps(detail, ensure_ascii=False, sort_keys=True),
             prev_hash, digest),
        )
        self.ledger.db.commit()

    def verify_chain(self) -> list[str]:
        errors = []
        previous = AUDIT_ZERO
        for row in self.ledger.db.execute(
            "SELECT * FROM cloud_update_audit ORDER BY rowid"
        ):
            if row["prev_hash"] != previous:
                errors.append(f"prev_hash 不符：{row['audit_id']}")
            try:
                detail = json.loads(row["detail_json"] or "{}")
            except json.JSONDecodeError:
                detail = {}
            body = {
                "candidate_id": row["candidate_id"],
                "action": row["action"],
                "actor": row["actor"],
                "at": row["at"],
                "detail": detail,
                "prev_hash": row["prev_hash"],
            }
            digest = hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()
            if digest != row["hash"]:
                errors.append(f"审计哈希不符：{row['audit_id']}")
            previous = row["hash"]
        return errors

    def propose(
        self,
        kind: str,
        *,
        title: str,
        summary: str,
        candidate: dict,
        diff: dict,
        evidence: list,
        validation: dict,
        before: Optional[dict] = None,
        model: str = "",
        source: str = "cloud-api",
        actor: str = "cloud-api",
    ) -> dict:
        if kind not in KINDS:
            raise CloudUpdateError(f"未知候选类型：{kind}")
        candidate_id = "CU-" + ulid()[:16]
        now = _now()
        self.ledger.db.execute(
            """INSERT INTO cloud_update_candidates(
                   id,kind,title,summary,candidate_json,diff_json,evidence_json,
                   validation_json,before_json,state,source,model,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,'PENDING',?,?,?)""",
            (
                candidate_id, kind, title, summary,
                json.dumps(candidate, ensure_ascii=False, sort_keys=True),
                json.dumps(diff, ensure_ascii=False, sort_keys=True),
                json.dumps(evidence, ensure_ascii=False, sort_keys=True),
                json.dumps(validation, ensure_ascii=False, sort_keys=True),
                json.dumps(before or {}, ensure_ascii=False, sort_keys=True),
                source, model, now,
            ),
        )
        self.ledger.db.commit()
        self._audit(candidate_id, "PROPOSE", actor, {
            "kind": kind, "title": title,
        })
        return self.get(candidate_id)

    def get(self, candidate_id: str) -> dict:
        row = self.ledger.db.execute(
            "SELECT * FROM cloud_update_candidates WHERE id=?",
            (candidate_id,),
        ).fetchone()
        if row is None:
            raise CloudUpdateError(f"候选不存在：{candidate_id}")
        item = dict(row)
        for field in ("candidate", "diff", "evidence", "validation",
                      "before", "result"):
            key = field + "_json"
            try:
                item[field] = json.loads(item.pop(key) or "{}")
            except json.JSONDecodeError:
                item[field] = {}
        return item

    def list(self, *, state: Optional[str] = "PENDING",
             kind: Optional[str] = None) -> list[dict]:
        sql = "SELECT * FROM cloud_update_candidates"
        args = []
        where = []
        if state:
            where.append("state=?")
            args.append(state)
        if kind:
            where.append("kind=?")
            args.append(kind)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, id DESC"
        return [self.get(row["id"]) for row in self.ledger.db.execute(sql, args)]

    def reject(self, candidate_id: str, *, actor: str, reason: str = "") -> dict:
        row = self.get(candidate_id)
        if row["state"] != "PENDING":
            raise CloudUpdateError(f"候选状态不允许驳回：{row['state']}")
        self.ledger.db.execute(
            "UPDATE cloud_update_candidates SET state='REJECTED', decided_at=?, "
            "decided_by=?, reason=? WHERE id=?",
            (_now(), actor, reason, candidate_id),
        )
        self.ledger.db.commit()
        self._audit(candidate_id, "REJECT", actor, {"reason": reason})
        return self.get(candidate_id)

    def confirm(self, candidate_id: str, *, actor: str) -> dict:
        row = self.get(candidate_id)
        if row["state"] != "PENDING":
            raise CloudUpdateError(f"候选状态不允许确认：{row['state']}")
        if row["kind"] == "policy":
            result = self._apply_policy(row["candidate"])
        elif row["kind"] == "law":
            result = self._apply_law(row)
        elif row["kind"] == "vocabulary":
            result = self._apply_vocabulary(row)
        else:
            raise CloudUpdateError(f"未知类型：{row['kind']}")
        now = _now()
        self.ledger.db.execute(
            "UPDATE cloud_update_candidates SET state='APPLIED', decided_at=?, "
            "decided_by=?, applied_at=?, result_json=? WHERE id=?",
            (now, actor, now,
             json.dumps(result, ensure_ascii=False, sort_keys=True),
             candidate_id),
        )
        self.ledger.db.commit()
        self._audit(candidate_id, "CONFIRM", actor, {"kind": row["kind"]})
        self._audit(candidate_id, "APPLY", actor, result)
        return self.get(candidate_id)

    def rollback(self, candidate_id: str, *, actor: str) -> dict:
        row = self.get(candidate_id)
        if row["state"] != "APPLIED":
            raise CloudUpdateError(f"候选状态不允许回滚：{row['state']}")
        if row["kind"] == "policy":
            result = self._rollback_policy(row)
        elif row["kind"] == "law":
            result = self._rollback_law(row)
        elif row["kind"] == "vocabulary":
            result = self._rollback_vocabulary(row)
        else:
            raise CloudUpdateError(f"未知类型：{row['kind']}")
        now = _now()
        self.ledger.db.execute(
            "UPDATE cloud_update_candidates SET state='ROLLED_BACK', "
            "rolled_back_at=?, result_json=? WHERE id=?",
            (now, json.dumps(result, ensure_ascii=False, sort_keys=True),
             candidate_id),
        )
        self.ledger.db.commit()
        self._audit(candidate_id, "ROLLBACK", actor, result)
        return self.get(candidate_id)

    def _apply_policy(self, candidate: dict) -> dict:
        pack = candidate.get("pack") if isinstance(candidate, dict) else None
        if not isinstance(pack, dict):
            raise CloudUpdateError("政策候选缺 pack")
        store = PolicyPackStore(self.ledger)
        proposed = store.propose(
            pack, source="cloud-api", actor="cloud-model"
        )
        candidate_id = proposed.get("id") if isinstance(proposed, dict) else proposed
        confirmed = store.confirm(candidate_id, by="云端更新确认")
        pack_id = str(confirmed.get("pack_id") or pack.get("pack_id") or "")
        if not pack_id:
            raise CloudUpdateError("确认后没有找到生效政策包")
        self._sync_tax_settings()
        return {
            "policy_candidate_id": candidate_id,
            "pack_id": pack_id,
            "applied": bool(confirmed.get("applied")),
        }

    def _rollback_policy(self, row: dict) -> dict:
        pack_id = str((row.get("result") or {}).get("pack_id") or "")
        if not pack_id:
            raise CloudUpdateError("候选没有关联政策包")
        before_rules = (row.get("before") or {}).get("rules") or []
        self.ledger.db.execute(
            "UPDATE policy_packs SET status='ROLLED_BACK' WHERE pack_id=?",
            (pack_id,),
        )
        by_rule = {}
        for item in before_rules:
            by_rule.setdefault(str(item.get("rule_id") or ""), []).append(item)
        restored = []
        today = dt.date.today().isoformat()
        for rule_id, items in by_rule.items():
            active = [
                item for item in items
                if str(item.get("status") or "").upper() == "ACTIVE"
                and str(item.get("effective_from") or "0000-01-01") <= today
            ]
            active.sort(key=lambda item: int(item.get("version") or 0), reverse=True)
            target = active[0] if active else None
            self.ledger.db.execute(
                "UPDATE rules SET status='RETIRED' WHERE rule_id=?", (rule_id,)
            )
            if target:
                self.ledger.db.execute(
                    "UPDATE rules SET status='ACTIVE', effective_to=? "
                    "WHERE rule_id=? AND version=?",
                    (
                        target.get("effective_to"),
                        rule_id,
                        int(target.get("version") or 0),
                    ),
                )
                restored.append({
                    "rule_id": rule_id,
                    "version": int(target.get("version") or 0),
                })
        self.ledger.db.commit()
        self._sync_tax_settings()
        return {"pack_id": pack_id, "restored_rules": restored}

    def _sync_tax_settings(self):
        if self.finance_store is None:
            return
        from tax_rules import tax_rates

        settings = self.finance_store.get_settings()
        current = settings.get("tax") or {}
        rates = tax_rates(self.ledger, fallback=current)
        updates = {
            "vat_rate": rates.get("vat_rate", current.get("vat_rate", 0.01)),
            "vat_monthly_exemption_threshold": rates.get(
                "vat_monthly_exemption",
                current.get("vat_monthly_exemption_threshold", 100000.0),
            ),
            "vat_quarterly_exemption_threshold": rates.get(
                "vat_quarterly_exemption",
                current.get("vat_quarterly_exemption_threshold", 300000.0),
            ),
            "vat_filing_frequency": rates.get(
                "vat_frequency", current.get("vat_filing_frequency", "按季")
            ),
            "surcharge_rate": rates.get(
                "surtax_rate", current.get("surcharge_rate", 0.06)
            ),
            "cit_rate": rates.get("cit_rate", current.get("cit_rate", 0.05)),
            "cit_filing_frequency": rates.get(
                "cit_frequency", current.get("cit_filing_frequency", "按季")
            ),
            "small_low_profit": bool(
                rates.get("cit_small_micro", current.get("small_low_profit", True))
            ),
        }
        settings.setdefault("tax", {}).update(updates)
        self.finance_store.save_settings(settings)

    def _apply_law(self, row: dict) -> dict:
        changes = row["candidate"].get("changes") or []
        updated = []
        for change in changes:
            ref = change["reference_id"]
            if change["operation"] == "retire":
                self.ledger.db.execute(
                    "UPDATE legal_references SET status='RETIRED', version=version+1, "
                    "updated_at=? WHERE reference_id=?",
                    (_now(), ref),
                )
            else:
                self.ledger.db.execute(
                    """INSERT INTO legal_references(
                           reference_id,doc_no,title,authority,category,issued_at,
                           effective_from,expires,url,summary,status,source,version,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,'ACTIVE','cloud-api',1,?)
                       ON CONFLICT(reference_id) DO UPDATE SET
                           doc_no=excluded.doc_no,title=excluded.title,
                           authority=excluded.authority,category=excluded.category,
                           issued_at=excluded.issued_at,effective_from=excluded.effective_from,
                           expires=excluded.expires,url=excluded.url,summary=excluded.summary,
                           status='ACTIVE',source='cloud-api',version=version+1,
                           updated_at=excluded.updated_at""",
                    (
                        ref, change.get("doc_no", ""), change.get("title", ""),
                        change.get("authority", ""), change.get("category", "law"),
                        change.get("issued_at", ""), change.get("effective_from", ""),
                        change.get("expires", ""), change.get("url", ""),
                        change.get("summary", ""), _now(),
                    ),
                )
            updated.append(ref)
        self.ledger.db.commit()
        return {"reference_ids": updated}

    def _rollback_law(self, row: dict) -> dict:
        before_rows = {item["reference_id"]: item
                       for item in (row.get("before") or {}).get("references", [])}
        restored = []
        for change in row["candidate"].get("changes") or []:
            ref = change["reference_id"]
            before = before_rows.get(ref)
            if not before:
                self.ledger.db.execute(
                    "DELETE FROM legal_references WHERE reference_id=?", (ref,)
                )
            else:
                self.ledger.db.execute(
                    """UPDATE legal_references SET
                           doc_no=?,title=?,authority=?,category=?,issued_at=?,
                           effective_from=?,expires=?,url=?,summary=?,status=?,
                           source=?,version=?,updated_at=? WHERE reference_id=?""",
                    (
                        before.get("doc_no", ""), before.get("title", ""),
                        before.get("authority", ""), before.get("category", "law"),
                        before.get("issued_at", ""), before.get("effective_from", ""),
                        before.get("expires", ""), before.get("url", ""),
                        before.get("summary", ""), before.get("status", "ACTIVE"),
                        before.get("source", "cloud"), int(before.get("version") or 1),
                        _now(), ref,
                    ),
                )
            restored.append(ref)
        self.ledger.db.commit()
        return {"reference_ids": restored}

    def _apply_vocabulary(self, row: dict) -> dict:
        doc = _json_load(self.vocab_path, [])
        records = (
            doc.get("科目", doc.get("accounts", []))
            if isinstance(doc, dict) else doc
        )
        records = [item for item in records if isinstance(item, dict)]
        by_id = {str(item.get("id")): item for item in records}
        changes = row["candidate"].get("changes") or []
        for change in changes:
            record = by_id.get(str(change["record_id"]))
            if record is None:
                raise CloudUpdateError(f"词库记录已不存在：{change['record_id']}")
            record["layer2"] = list(change["layer2"])
            record["layer3"] = list(change["layer3"])
            record["version"] = int(record.get("version") or 2) + 1
            record["updated_at"] = _now()
            record["updated_by"] = "cloud-update-confirmed"
        self._write_vocab_atomic(doc)
        return {
            "record_ids": [change["record_id"] for change in changes],
            "sha256": hashlib.sha256(self.vocab_path.read_bytes()).hexdigest(),
        }

    def _rollback_vocabulary(self, row: dict) -> dict:
        doc = _json_load(self.vocab_path, [])
        records = (
            doc.get("科目", doc.get("accounts", []))
            if isinstance(doc, dict) else doc
        )
        records = [item for item in records if isinstance(item, dict)]
        by_id = {str(item.get("id")): item for item in records}
        before = {
            str(item["id"]): item
            for item in (row.get("before") or {}).get("records", [])
        }
        after = {
            str(item["id"]): item
            for item in (row.get("validation") or {}).get("after", [])
        }
        for change in row["candidate"].get("changes") or []:
            rid = str(change["record_id"])
            current = by_id.get(rid)
            expected = after.get(rid)
            if current is None:
                raise CloudUpdateError(f"词库记录已不存在，无法回滚：{rid}")
            if expected and (
                _normalize_terms(current.get("layer2")) != expected["layer2"]
                or _normalize_terms(current.get("layer3")) != expected["layer3"]
            ):
                raise CloudUpdateError(
                    f"词库记录 {rid} 已被其他更新修改，请先回滚后续更新"
                )
            old = before.get(rid)
            if old is None:
                raise CloudUpdateError(f"缺少词条回滚快照：{rid}")
            current["layer2"] = list(old["layer2"])
            current["layer3"] = list(old["layer3"])
            current["version"] = int(old.get("version") or 2)
            current.pop("updated_at", None)
            current.pop("updated_by", None)
        self._write_vocab_atomic(doc)
        return {
            "record_ids": [change["record_id"]
                           for change in row["candidate"].get("changes") or []],
            "sha256": hashlib.sha256(self.vocab_path.read_bytes()).hexdigest(),
        }

    def _write_vocab_atomic(self, doc: Any):
        temp = self.vocab_path.with_name(f".{self.vocab_path.name}.{ulid()[:8]}.tmp")
        temp.write_text(
            json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temp, self.vocab_path)


def create_candidate(
    store: CloudUpdateStore,
    kind: str,
    *,
    source_text: str = "",
    cloud_output: Optional[dict] = None,
    model: str = "",
    base_url: str = DEFAULT_BASE_URL,
    api_key: str = "",
    source: str = "cloud-api",
    timeout: float = 120.0,
) -> dict:
    if kind not in KINDS:
        raise CloudUpdateError(f"未知建议类型：{kind}")
    if cloud_output is None:
        cloud_output = request_cloud_suggestion(
            kind,
            source_text=source_text,
            ledger=store.ledger,
            vocab_path=store.vocab_path,
            model=model or DEFAULT_MODEL,
            base_url=base_url,
            api_key=api_key,
            timeout=timeout,
        )
    if (
        kind in {"law", "vocabulary"}
        and isinstance(cloud_output, dict)
        and isinstance(cloud_output.get("json"), dict)
    ):
        cloud_output = cloud_output["json"]
    if kind == "policy":
        candidate, validation, context = _policy_candidate(
            cloud_output, source_text=source_text, model=model
        )
        diff = {
            "current": _policy_snapshot(store.ledger),
            "proposed": candidate["pack"].get("rules") or [],
        }
        before = {"rules": diff["current"]}
    elif kind == "law":
        candidate, validation, context = _law_candidate(cloud_output)
        before_refs = _legal_snapshot(store.ledger)
        diff = {
            "before": before_refs,
            "changes": candidate["changes"],
        }
        before = {"references": [
            item for item in before_refs
            if item["reference_id"] in {
                change["reference_id"] for change in candidate["changes"]
            }
        ]}
    else:
        candidate, validation, context = _vocab_candidate(
            cloud_output, store.vocab_path
        )
        diff = {
            "before": context["before"],
            "after": context["after"],
        }
        before = {"records": context["before"]}
    validation = {**validation, "before": before, **{
        "after": context.get("after", [])
    }}
    return store.propose(
        kind,
        title=str(context.get("title") or (
            candidate.get("title") if isinstance(candidate, dict) else ""
        ) or kind),
        summary=str(context.get("summary") or ""),
        candidate=candidate,
        diff=diff,
        evidence=list(context.get("evidence") or []),
        validation=validation,
        before=before,
        model=model or str(context.get("model") or ""),
        source=source,
        actor="cloud-model",
    )
