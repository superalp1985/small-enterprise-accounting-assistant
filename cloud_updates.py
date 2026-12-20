#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Cloud-assisted policy, legal-reference and vocabulary update workflow.

The cloud endpoint only produces a candidate. Validation, human confirmation,
application, rollback and audit are all local and deterministic.
"""
from __future__ import annotations

import datetime as dt
import copy
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from xml.etree import ElementTree
from pathlib import Path
from typing import Any, Dict, List, Optional
from contextlib import ExitStack, contextmanager

from ledger import Ledger, _canonical, ulid
from policy_cloud import (
    CloudPolicyError,
    build_candidate as build_policy_candidate,
    llm_candidate as request_policy_candidate,
    validate_candidate as validate_policy_candidate,
)
from policy_pack import PolicyPackStore, pack_sha256
from tax_rules import RULE_ID_BY_KIND


KINDS = ("policy", "law", "vocabulary")
STATES = ("PENDING", "APPLYING", "APPLIED", "ROLLING_BACK", "REJECTED", "ROLLED_BACK")
DEFAULT_BASE_URL = "http://127.0.0.1:8010/v1"
DEFAULT_MODEL = "hermes-current"
AUDIT_ZERO = "0" * 64

_OPERATION_LOCKS_GUARD = threading.Lock()
_OPERATION_LOCKS: dict[str, threading.RLock] = {}


class _OperationBusy(Exception):
    pass


@contextmanager
def _ledger_operation_lock(ledger_path: Path | str, *, blocking: bool):
    """Serialize cross-connection update work and file compensation."""
    lock_path = _operation_lock_path(ledger_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _OPERATION_LOCKS_GUARD:
        local_lock = _OPERATION_LOCKS.setdefault(str(lock_path), threading.RLock())
    if not local_lock.acquire(timeout=600 if blocking else 0):
        raise _OperationBusy()
    handle = None
    process_locked = False
    try:
        handle = open(lock_path, "a+b")
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        while True:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(
                        handle.fileno(),
                        fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB),
                    )
                process_locked = True
                break
            except OSError:
                if not blocking:
                    raise _OperationBusy()
                time.sleep(0.05)
        yield
    finally:
        if handle is not None:
            if process_locked:
                try:
                    handle.seek(0)
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            handle.close()
        local_lock.release()


def _operation_lock_path(resource_path: Path | str) -> Path:
    return Path(str(resource_path) + ".cloud.lock").resolve()


@contextmanager
def _cloud_operation_locks(
    ledger_path: Path | str,
    vocab_path: Path | str,
    *,
    blocking: bool,
):
    resources = sorted(
        {str(Path(ledger_path).resolve()), str(Path(vocab_path).resolve())},
        key=lambda item: str(_operation_lock_path(item)),
    )
    with ExitStack() as stack:
        for resource in resources:
            stack.enter_context(
                _ledger_operation_lock(resource, blocking=blocking)
            )
        yield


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


def _today() -> str:
    return dt.date.today().isoformat()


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


def _vocab_owner_conflicts(records: list[dict]) -> list[str]:
    owners: Dict[str, set[str]] = {}
    errors: list[str] = []
    for row in records:
        rid = str(row.get("id"))
        for term in _normalize_terms(row.get("layer2")) + _normalize_terms(row.get("layer3")):
            if len(term) < 2 or len(term) > 60:
                errors.append(f"记录 {rid} 存在非法长度词条：{term}")
            owners.setdefault(term.casefold(), set()).add(rid)
    errors.extend(
        f"词条“{term}”被多个记录共同拥有：{sorted(ids)}"
        for term, ids in owners.items() if len(ids) > 1
    )
    return errors


def _vocab_new_owner_conflicts(
    before_records: list[dict], after_records: list[dict],
) -> list[str]:
    """Reject newly introduced ownership conflicts while preserving approved
    legacy ambiguities already present in the production vocabulary."""
    baseline = set(_vocab_owner_conflicts(before_records))
    return [
        message for message in _vocab_owner_conflicts(after_records)
        if message not in baseline
    ]


MANAGED_VOCAB_KEYS = (
    "reviewed", "review_status", "reviewed_by", "reviewed_at",
    "updated_at", "updated_by", "cloud_update_request_id",
)


def _managed_vocab_metadata(record: dict) -> dict:
    return {
        key: record[key] for key in MANAGED_VOCAB_KEYS if key in record
    }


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
            "effective_from, expires, url, summary, status, source, version, updated_at "
            "FROM legal_references ORDER BY reference_id"
        ).fetchall()
        return [dict(row) for row in rows]
    except Exception as exc:
        raise CloudUpdateError("读取现行法规快照失败，不能创建更新候选") from exc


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


    except Exception as exc:
        raise CloudUpdateError("读取现行政策规则快照失败，不能创建更新候选") from exc


def _cloud_user_prompt(kind: str, source_text: str, snapshot: Any) -> str:
    if kind == "policy":
        schema = {
            "pack_id": "str",
            "version": "str",
            "issued_at": "YYYY-MM-DD",
            "effective_from": "YYYY-MM-DD",
            "effective_to": "YYYY-MM-DD|empty",
            "basis": [{
                "doc_no": "str", "title": "str", "date": "YYYY-MM-DD",
                "expires": "YYYY-MM-DD|empty", "url": "https://*.gov.cn/...",
            }],
            "rules": [{
                "rule_id": "str", "kind": "TAX_RATE|THRESHOLD|...",
                "body": {}, "effective_from": "YYYY-MM-DD",
            }],
        }
        instruction = (
            "根据现行规则和用户提供的官方原文提出政策包建议。"
            "basis.url 必须来自原文中的官方 .gov.cn 地址，不得编造；"
            "TAX_RATE 的 body.rate 必须规范为如 1/100 的分数串；"
            "THRESHOLD 的金额统一换算为元、人数统一为人的数值。"
            "无法确认就返回空 rules。"
        )
    elif kind == "law":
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
    source_errors = list(result.get("blocking_errors") or result.get("errors") or [])
    if result.get("used") != "llm":
        raise CloudUpdateError("政策候选校验失败：云端政策包未通过强校验")
    model_errors = list(validate_policy_candidate(result.get("pack") or {}))
    basis = (result.get("pack") or {}).get("basis") or []
    if not basis or not all(_official_url(str(item.get("url") or ""))
                            for item in basis if isinstance(item, dict)):
        model_errors.append("政策依据必须包含 https 的 .gov.cn 官方 URL")
    if model_errors:
        raise CloudUpdateError("政策候选校验失败：" + "；".join(dict.fromkeys(model_errors)))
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
        "blocking_errors": list(dict.fromkeys(source_errors)),
    }
    return normalized, {
        "confidence": "machine-validated",
        "review_state": "pending-user-confirmation",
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
    return normalized, {
        "confidence": "machine-validated",
        "review_state": "pending-user-confirmation",
    }, normalized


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
            "metadata": {
                key: source_record[key]
                for key in (
                    "reviewed", "review_status", "reviewed_by", "reviewed_at",
                    "updated_at", "updated_by",
                    "cloud_update_request_id",
                )
                if key in source_record
            },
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
    final_by_id = {str(row.get("id")): dict(row) for row in records}
    for after in after_rows:
        final_by_id[str(after["id"])] = {
            **final_by_id.get(str(after["id"]), {}), **after,
        }
    errors.extend(_vocab_new_owner_conflicts(
        records, list(final_by_id.values())
    ))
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
        "resource": {"path": str(Path(vocab_path).resolve())},
    }
    return normalized, {
        "confidence": "machine-validated",
        "review_state": "pending-user-confirmation",
    }, context


def _sync_tax_settings_projection_body(
    ledger: Ledger, finance_store: Any, *, on: Optional[str] = None,
) -> dict:
    """Project currently effective tax rules into FinanceDataStore settings."""
    if finance_store is None:
        return {}
    from tax_rules import tax_rates

    when = on or _today()
    settings = finance_store.get_settings()
    current = settings.get("tax") or {}
    policy_applied = ledger.db.execute(
        "SELECT 1 FROM rules WHERE pack_id IS NOT NULL "
        "AND pack_id NOT IN ('', 'builtin-v1') LIMIT 1"
    ).fetchone()
    if policy_applied:
        remember_policy_settings_baseline(ledger, finance_store)
    baseline_row = ledger.db.execute(
        "SELECT value FROM schema_meta "
        "WHERE key='policy_settings_baseline_json'"
    ).fetchone()
    baseline = current
    if baseline_row:
        try:
            loaded = json.loads(baseline_row["value"])
            if isinstance(loaded, dict):
                baseline = loaded
        except (TypeError, json.JSONDecodeError):
            baseline = current
    rates = tax_rates(ledger, on=when, fallback={})
    sources = rates.get("sources") or {}
    def selected(tax: str, rule_key: str, setting_keys: tuple[str, ...],
                 default: Any = None) -> Any:
        if sources.get(tax):
            return rates.get(rule_key, default)
        for source in (baseline, current):
            for setting_key in setting_keys:
                if setting_key in source:
                    return source[setting_key]
        return default

    updates = {
        "vat_rate": selected("vat", "vat_rate", ("vat_rate",), 0.01),
        "vat_monthly_exemption_threshold": selected(
            "vat", "vat_monthly_exemption",
            ("vat_monthly_exemption_threshold",), 100000.0,
        ),
        "vat_quarterly_exemption_threshold": selected(
            "vat", "vat_quarterly_exemption",
            ("vat_quarterly_exemption_threshold",), 300000.0,
        ),
        "vat_filing_frequency": selected(
            "vat", "vat_frequency", ("vat_filing_frequency",), "按季"
        ),
        "surcharge_rate": selected(
            "surtax", "surtax_rate", ("surcharge_rate",), 0.06
        ),
        "cit_rate": selected("cit", "cit_rate", ("cit_rate",), 0.05),
        "cit_taxable_threshold": selected(
            "cit", "cit_taxable_threshold",
            ("cit_taxable_threshold", "cit_taxable_income_limit"), 3000000.0,
        ),
        "cit_taxable_income_limit": selected(
            "cit", "cit_taxable_threshold",
            ("cit_taxable_income_limit", "cit_taxable_threshold"), 3000000.0,
        ),
        "cit_filing_frequency": selected(
            "cit", "cit_frequency", ("cit_filing_frequency",), "按季"
        ),
        "small_low_profit": bool(selected(
            "cit", "cit_small_micro", ("small_low_profit",), True
        )),
    }
    settings.setdefault("tax", {}).update(updates)
    with finance_store.suspend_document_listener():
        finance_store.save_settings(settings)
    _schedule_policy_settings_refresh(ledger, when, commit=False)
    return updates


def sync_tax_settings_projection(ledger: Ledger, finance_store: Any,
                                 *, on: Optional[str] = None) -> dict:
    """Project settings without ever committing a caller-owned transaction."""
    if finance_store is None:
        return {}
    if ledger.db.in_transaction:
        raise CloudUpdateError(
            "SQLite 事务尚未提交，禁止向财务设置文件执行外部投影；"
            "提交后由政策同步待办消费"
        )
    ledger.db.execute("BEGIN IMMEDIATE")
    try:
        result = _sync_tax_settings_projection_body(
            ledger, finance_store, on=on
        )
    except Exception:
        if ledger.db.in_transaction:
            ledger.db.rollback()
        raise
    ledger.db.commit()
    return result


def remember_policy_settings_baseline(ledger: Ledger, finance_store: Any) -> None:
    """Remember pre-policy user settings once for future expiry restoration."""
    if finance_store is None:
        return
    existing = ledger.db.execute(
        "SELECT 1 FROM schema_meta "
        "WHERE key='policy_settings_baseline_json'"
    ).fetchone()
    if existing:
        return
    baseline = dict(finance_store.get_settings().get("tax") or {})
    ledger.db.execute(
        "INSERT OR REPLACE INTO schema_meta(key,value) "
        "VALUES('policy_settings_baseline_json',?)",
        (json.dumps(baseline, ensure_ascii=False, sort_keys=True),),
    )


def _schedule_policy_settings_refresh(
    ledger: Ledger,
    on: Optional[str] = None,
    *,
    commit: bool = True,
) -> None:
    if commit and ledger.db.in_transaction:
        raise CloudUpdateError(
            "调用方事务中刷新政策设置时必须传入 commit=False"
        )
    when = on or _today()
    transitions = []
    for row in ledger.db.execute(
        "SELECT effective_from, effective_to FROM rules "
        "WHERE status='ACTIVE'"
    ).fetchall():
        start = str(row["effective_from"] or "")
        end = str(row["effective_to"] or "")
        if start and start > when:
            transitions.append(start)
        if end and end > when:
            transitions.append(end)
    if transitions:
        next_date = min(transitions)
        ledger.db.execute(
            "INSERT OR REPLACE INTO schema_meta(key,value) "
            "VALUES('policy_settings_refresh_on',?)",
            (next_date,),
        )
    else:
        ledger.db.execute(
            "DELETE FROM schema_meta WHERE key='policy_settings_refresh_on'"
        )
    ledger.db.execute(
        "INSERT OR REPLACE INTO schema_meta(key,value) "
        "VALUES('policy_settings_projected_on',?)",
        (when,),
    )
    if commit:
        ledger.db.commit()


def refresh_scheduled_policy_settings(
    ledger: Ledger, finance_store: Any, *, on: Optional[str] = None,
) -> dict:
    """Apply a confirmed future policy when its effective date is reached."""
    if finance_store is None:
        return {}
    if ledger.db.in_transaction:
        raise CloudUpdateError(
            "账本连接存在未提交事务，不能执行独立政策设置刷新"
        )
    when = on or _today()
    row = ledger.db.execute(
        "SELECT value FROM schema_meta "
        "WHERE key='policy_settings_refresh_on'"
    ).fetchone()
    pending = ledger.db.execute(
        "SELECT value FROM schema_meta "
        "WHERE key='policy_settings_sync_pending'"
    ).fetchone()
    if not pending and not (row and str(row["value"] or "") <= when):
        return {}
    updates = sync_tax_settings_projection(ledger, finance_store, on=when)
    if pending:
        ledger.db.execute(
            "DELETE FROM schema_meta WHERE key='policy_settings_sync_pending' "
            "AND value=?",
            (pending["value"],),
        )
    ledger.db.commit()
    return updates


def has_pending_candidate_settings(ledger: Ledger) -> bool:
    try:
        rows = ledger.db.execute(
            "SELECT result_json FROM cloud_update_candidates "
            "WHERE state IN ('APPLIED','ROLLED_BACK')"
        ).fetchall()
    except Exception:
        return False
    for row in rows:
        try:
            result = json.loads(row["result_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(result, dict) and result.get("settings_sync_pending"):
            return True
    return False


def reconcile_pending_policy_settings(
    ledger: Ledger, finance_store: Any,
) -> dict:
    """Consume only policy settings projection tasks without touching vocab files."""
    if finance_store is None:
        return {}
    if ledger.db.in_transaction:
        raise CloudUpdateError(
            "账本连接存在未提交事务，不能执行独立政策待办补偿"
        )
    pending_row = ledger.db.execute(
        "SELECT value FROM schema_meta "
        "WHERE key='policy_settings_sync_pending'"
    ).fetchone()
    pending_token = str(pending_row["value"]) if pending_row else ""
    rows = ledger.db.execute(
        "SELECT id, state, result_json FROM cloud_update_candidates "
        "WHERE state IN ('APPLIED','ROLLED_BACK')"
    ).fetchall()
    eligible = []
    for row in rows:
        try:
            result = json.loads(row["result_json"] or "{}")
        except json.JSONDecodeError:
            continue
        if not isinstance(result, dict) or not result.get("settings_sync_pending"):
            continue
        updated = dict(result)
        updated["settings_sync_pending"] = False
        eligible.append((
            str(row["id"]),
            str(row["state"]),
            str(row["result_json"] or "{}"),
            json.dumps(updated, ensure_ascii=False, sort_keys=True),
        ))
    if not pending_token and not eligible:
        return {}
    updates = sync_tax_settings_projection(ledger, finance_store)
    started = False
    try:
        ledger.db.execute("BEGIN IMMEDIATE")
        started = True
        for candidate_id, state, old_result, new_result in eligible:
            cursor = ledger.db.execute(
                "UPDATE cloud_update_candidates SET result_json=? "
                "WHERE id=? AND state=? AND result_json=?",
                (new_result, candidate_id, state, old_result),
            )
            if cursor.rowcount == 1:
                append_cloud_audit(
                    ledger, candidate_id, "SETTINGS_SYNC", "system",
                    {"state": state},
                )
        if pending_token:
            ledger.db.execute(
                "DELETE FROM schema_meta "
                "WHERE key='policy_settings_sync_pending' AND value=?",
                (pending_token,),
            )
        ledger.db.commit()
    except Exception:
        if started and ledger.db.in_transaction:
            ledger.db.rollback()
        raise
    return updates


def append_cloud_audit(
    ledger: Ledger,
    candidate_id: str,
    action: str,
    actor: str,
    detail: dict,
) -> str:
    """Append one hash-chained audit row on the caller's transaction."""
    previous = ledger.db.execute(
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
    ledger.db.execute(
        "INSERT INTO cloud_update_audit(audit_id,candidate_id,action,actor,at,"
        "detail_json,prev_hash,hash) VALUES(?,?,?,?,?,?,?,?)",
        (
            audit_id, candidate_id, action, actor, at,
            json.dumps(detail, ensure_ascii=False, sort_keys=True),
            prev_hash, digest,
        ),
    )
    return audit_id


class CloudUpdateStore:
    def __init__(
        self,
        ledger: Ledger,
        *,
        vocab_path: Path | str,
        semantic_categories_path: Path | str | None = None,
        finance_store: Any = None,
    ):
        self.ledger = ledger
        self.vocab_path = Path(vocab_path).resolve()
        if semantic_categories_path is None:
            sibling = self.vocab_path.with_name(
                "semantic_categories_small_enterprise.json"
            )
            semantic_categories_path = sibling if sibling.exists() else None
        self.semantic_categories_path = (
            Path(semantic_categories_path).resolve()
            if semantic_categories_path is not None else None
        )
        self.finance_store = finance_store
        self.recovery_errors: list[str] = []
        self._ensure_runtime_columns()
        self.recover_interrupted()

    def _semantic_category_bytes(self) -> Optional[bytes]:
        path = self.semantic_categories_path
        return path.read_bytes() if path is not None and path.exists() else None

    def _sync_semantic_vocab_digest(self, records: list[dict]) -> None:
        path = self.semantic_categories_path
        if path is None or not path.exists():
            return
        from model_runner import semantic_records_digest
        document = _json_load(path, None)
        if not isinstance(document, dict):
            raise CloudUpdateError("语义分类文件无法解析，不能同步词库摘要")
        metadata = dict(document.get("metadata") or {})
        metadata["vocab_sha256"] = semantic_records_digest(records)
        document["metadata"] = metadata
        encoded = (
            json.dumps(document, ensure_ascii=False, indent=1) + "\n"
        ).encode("utf-8")
        self._write_bytes_atomic(encoded, path)

    def _ensure_runtime_columns(self):
        columns = {
            row["name"] for row in self.ledger.db.execute(
                "PRAGMA table_info(cloud_update_candidates)"
            ).fetchall()
        }
        for name in ("apply_owner", "apply_started_at", "rollback_owner",
                     "rollback_started_at"):
            if name not in columns:
                if self.ledger.db.in_transaction:
                    raise CloudUpdateError(
                        "账本连接存在未提交事务，不能执行云端更新表结构迁移"
                    )
                self.ledger.db.execute(
                    f"ALTER TABLE cloud_update_candidates ADD COLUMN {name} TEXT"
                )
                self.ledger.db.commit()

    def recover_interrupted(self) -> list[str]:
        if self.ledger.db.in_transaction:
            return []
        try:
            with _cloud_operation_locks(
                self.ledger.path, self.vocab_path, blocking=False
            ):
                return self._recover_interrupted_locked()
        except _OperationBusy:
            return []

    def reconcile_pending_settings(self) -> None:
        """Consume persisted policy projection tasks without opening the panel."""
        if not self.ledger.db.in_transaction:
            self._reconcile_pending_settings()

    def _recover_interrupted_locked(self) -> list[str]:
        """Compensate stale interrupted operations, never a live confirmation."""
        cutoff = (
            dt.datetime.now() - dt.timedelta(seconds=300)
        ).isoformat(timespec="seconds")
        rows = [dict(row) for row in self.ledger.db.execute(
            "SELECT * FROM cloud_update_candidates "
            "WHERE (state='APPLYING' AND apply_started_at IS NOT NULL "
            "       AND apply_started_at <= ?) "
            "   OR (state='ROLLING_BACK' AND rollback_started_at IS NOT NULL "
            "       AND rollback_started_at <= ?)",
            (cutoff, cutoff),
        ).fetchall()]
        recovered = []
        for row in rows:
            try:
                self.ledger.db.execute("BEGIN IMMEDIATE")
                fresh_row = self.ledger.db.execute(
                    "SELECT * FROM cloud_update_candidates WHERE id=?",
                    (row.get("id"),),
                ).fetchone()
            except Exception as exc:
                if self.ledger.db.in_transaction:
                    self.ledger.db.rollback()
                self.recovery_errors.append(f"{row.get('id')}: {exc}")
                continue
            if fresh_row is None:
                self.ledger.db.rollback()
                continue
            fresh_row = dict(fresh_row)
            if any(
                fresh_row.get(key) != row.get(key)
                for key in (
                    "state", "apply_owner", "apply_started_at",
                    "rollback_owner", "rollback_started_at",
                )
            ):
                self.ledger.db.rollback()
                continue
            row = fresh_row
            parse_errors = []
            for field in ("candidate", "before", "result", "validation"):
                key = field + "_json"
                try:
                    row[field] = json.loads(row.get(key) or "{}")
                except (TypeError, json.JSONDecodeError):
                    row[field] = {}
                    parse_errors.append(field)
            try:
                kind = str(row.get("kind") or "")
                state = str(row.get("state") or "")
                if kind == "policy":
                    if any(
                        field in parse_errors
                        for field in ("candidate", "before", "result")
                    ):
                        raise CloudUpdateError(
                            "政策恢复现场 JSON 损坏，不能自动复位或回滚"
                        )
                    pack_id = str(
                        (row.get("candidate") or {}).get("pack_id")
                        or ((row.get("candidate") or {}).get("pack") or {}).get("pack_id")
                        or ""
                    )
                    result_pack_id = str(
                        (row.get("result") or {}).get("pack_id") or ""
                    )
                    if result_pack_id and pack_id and result_pack_id != pack_id:
                        raise CloudUpdateError(
                            "政策恢复现场包号冲突：候选与已保存结果不一致"
                        )
                    applied_rules = list((row.get("result") or {}).get("applied_rules") or [])
                    if state == "APPLYING" and not applied_rules:
                        # The real cloud path executes policy confirmation in
                        # one SQLite transaction and does not persist an
                        # applied_rules credential before commit. Without that
                        # credential we must not infer ownership by pack_id:
                        # an earlier operation may own the active pack.
                        self.ledger.db.execute(
                            "UPDATE cloud_update_candidates SET state='PENDING', "
                            "decided_at=NULL, decided_by=NULL, applied_at=NULL, "
                            "result_json='{}', apply_owner=NULL, "
                            "apply_started_at=NULL, rollback_owner=NULL, "
                            "rollback_started_at=NULL WHERE id=?",
                            (row["id"],),
                        )
                        recovery_result = {"recovered_after_interruption": True}
                    else:
                        if not pack_id or not applied_rules:
                            raise CloudUpdateError(
                                "政策回滚缺少本次实际写入规则凭据，不能按包号推断归属"
                            )
                        rollback_result = self._rollback_policy({
                            **row,
                            "result": {
                                "pack_id": result_pack_id or pack_id,
                                "applied_rules": applied_rules,
                                "application_id": (
                                    (row.get("result") or {}).get(
                                        "application_id", ""
                                    )
                                ),
                            },
                        })
                        recovery_result = {
                            **rollback_result,
                            "recovered_after_interruption": True,
                            # Persist the projection task even when recovery
                            # runs without a finance_store. A later bridge
                            # open will reconcile settings.
                            "settings_sync_pending": True,
                        }
                        self.ledger.db.execute(
                            "UPDATE cloud_update_candidates SET state='ROLLED_BACK', "
                            "rolled_back_at=?, result_json=?, apply_owner=NULL, "
                            "apply_started_at=NULL, rollback_owner=NULL, "
                            "rollback_started_at=NULL WHERE id=?",
                            (
                                _now(),
                                json.dumps(recovery_result, ensure_ascii=False),
                                row["id"],
                            ),
                        )
                elif kind == "law":
                    if state == "ROLLING_BACK":
                        self.ledger.db.execute(
                            "UPDATE cloud_update_candidates SET state='APPLIED', "
                            "rollback_owner=NULL, rollback_started_at=NULL "
                            "WHERE id=?",
                            (row["id"],),
                        )
                    else:
                        self.ledger.db.execute(
                            "UPDATE cloud_update_candidates SET state='PENDING', "
                            "decided_at=NULL, decided_by=NULL, applied_at=NULL, "
                            "result_json='{}', apply_owner=NULL, "
                            "apply_started_at=NULL WHERE id=?",
                            (row["id"],),
                        )
                elif kind == "vocabulary":
                    resource = (row.get("before") or {}).get("resource") or {}
                    resource_path = str(resource.get("path") or "").strip()
                    if resource_path:
                        if Path(resource_path).resolve() != self.vocab_path:
                            self.ledger.db.rollback()
                            continue
                    else:
                        raise CloudUpdateError(
                            "词库恢复任务缺少原始资源身份，不能自动终结"
                        )
                    if any(
                        field in parse_errors
                        for field in ("candidate", "before", "validation")
                    ):
                        raise CloudUpdateError(
                            "词库恢复现场 JSON 损坏，已保留现场"
                        )
                    if not self.vocab_path.exists():
                        raise CloudUpdateError("词库文件不存在，无法执行崩溃恢复")
                    doc = _json_load(self.vocab_path, None)
                    if doc is None:
                        raise CloudUpdateError("词库文件无法解析，不能报告恢复成功")
                    raw_records = (
                        doc.get("科目", doc.get("accounts", []))
                        if isinstance(doc, dict) else doc
                    )
                    records = [item for item in raw_records if isinstance(item, dict)]
                    by_id = {str(item.get("id")): item for item in records}
                    owner_errors_before = set(_vocab_owner_conflicts(records))
                    before_records = (row.get("before") or {}).get("records", [])
                    changes = [
                        change for change in (
                            (row.get("candidate") or {}).get("changes") or []
                        )
                        if isinstance(change, dict)
                    ]
                    validation_after = [
                        item for item in (
                            ((row.get("result") or {}).get("after_records")
                             or (row.get("validation") or {}).get("after") or [])
                        )
                        if isinstance(item, dict)
                    ]
                    change_ids = [
                        str(change.get("record_id"))
                        for change in changes
                        if change.get("record_id") is not None
                    ]
                    before_ids = [
                        str(before.get("id")) for before in before_records
                        if isinstance(before, dict) and before.get("id") is not None
                    ]
                    after_ids = [
                        str(after.get("id")) for after in validation_after
                        if after.get("id") is not None
                    ]
                    if (
                        not change_ids
                        or len(change_ids) != len(set(change_ids))
                        or len(before_ids) != len(set(before_ids))
                        or len(after_ids) != len(set(after_ids))
                        or set(change_ids) != set(before_ids)
                        or set(change_ids) != set(after_ids)
                    ):
                        raise CloudUpdateError(
                            "词库恢复快照与变更集合不完整或不一致，保留现场"
                        )
                    after_by_id = {
                        str(change.get("record_id")): change
                        for change in changes
                        if isinstance(change, dict) and change.get("record_id") is not None
                    }
                    validation_after_map = {
                        str(after.get("id")): after
                        for after in validation_after
                    }
                    restore_plan = []
                    for before in before_records:
                        record = by_id.get(str(before.get("id")))
                        if record is None:
                            raise CloudUpdateError(
                                f"词库记录 {before.get('id')} 不存在，不能报告恢复成功"
                            )
                        current_l2 = _normalize_terms(record.get("layer2"))
                        current_l3 = _normalize_terms(record.get("layer3"))
                        before_l2 = _normalize_terms(before.get("layer2"))
                        before_l3 = _normalize_terms(before.get("layer3"))
                        change = after_by_id.get(str(before.get("id"))) or {}
                        expected_after = validation_after_map.get(
                            str(before.get("id")), {}
                        )
                        if (
                            _normalize_terms(expected_after.get("layer2"))
                            != _normalize_terms(change.get("layer2"))
                            or _normalize_terms(expected_after.get("layer3"))
                            != _normalize_terms(change.get("layer3"))
                            or int(expected_after.get("version") or 0)
                            != int(before.get("version") or 2) + 1
                        ):
                            raise CloudUpdateError(
                                "词库候选与验证后快照不一致，保留现场"
                            )
                        after_l2 = _normalize_terms(expected_after.get("layer2"))
                        after_l3 = _normalize_terms(expected_after.get("layer3"))
                        if current_l2 == before_l2 and current_l3 == before_l3:
                            metadata_ok = (
                                _managed_vocab_metadata(record)
                                == (before.get("metadata") or {})
                            )
                            if (
                                int(record.get("version") or 2)
                                == int(before.get("version") or 2)
                                and metadata_ok
                            ):
                                continue
                            raise CloudUpdateError(
                                f"词库记录 {before.get('id')} 内容相同但版本或归属变化，"
                                "已保留现场"
                            )
                        if (
                            current_l2 == after_l2
                            and current_l3 == after_l3
                            and int(record.get("version") or 2)
                            == int(expected_after.get("version") or 0)
                        ):
                            managed_now = _managed_vocab_metadata(record)
                            if (row.get("result") or {}).get("after_records"):
                                managed_ok = (
                                    managed_now
                                    == _managed_vocab_metadata(expected_after)
                                )
                            else:
                                managed_ok = (
                                    managed_now.get("reviewed") is True
                                    and managed_now.get("review_status") == "approved"
                                    and managed_now.get("reviewed_by")
                                    == "cloud-update-user-confirmed"
                                    and managed_now.get("updated_by")
                                    == "cloud-update-confirmed"
                                    and str(managed_now.get("cloud_update_request_id") or "")
                                    == str(row.get("id") or "")
                                    and bool(managed_now.get("reviewed_at"))
                                    and bool(managed_now.get("updated_at"))
                                )
                            if managed_ok:
                                restore_plan.append(before)
                                continue
                        raise CloudUpdateError(
                            f"词库记录 {before.get('id')} 已被后续更新或第三方修改，"
                            "已保留现场并拒绝覆盖"
                        )
                    for before in restore_plan:
                        record = by_id[str(before.get("id"))]
                        record["layer2"] = list(before.get("layer2") or [])
                        record["layer3"] = list(before.get("layer3") or [])
                        record["version"] = int(before.get("version") or 2)
                        for key in (
                            "reviewed", "review_status", "reviewed_by", "reviewed_at",
                            "updated_at", "updated_by", "cloud_update_request_id",
                        ):
                            record.pop(key, None)
                        record.update(before.get("metadata") or {})
                    new_owner_errors = [
                        message for message in _vocab_owner_conflicts(records)
                        if message not in owner_errors_before
                    ]
                    if new_owner_errors:
                        raise CloudUpdateError(
                            "词库恢复会引入新的归属冲突："
                            + "；".join(new_owner_errors[:5])
                        )
                    if restore_plan:
                        self._write_vocab_and_digest(doc)
                        verify_doc = _json_load(self.vocab_path, None)
                        verify_records = {
                            str(item.get("id")): item
                            for item in _vocab_records(verify_doc)
                        }
                        for before in restore_plan:
                            current = verify_records.get(str(before.get("id")), {})
                            if (
                                _normalize_terms(current.get("layer2")) != _normalize_terms(before.get("layer2"))
                                or _normalize_terms(current.get("layer3")) != _normalize_terms(before.get("layer3"))
                                or int(current.get("version") or 2) != int(before.get("version") or 2)
                                or _managed_vocab_metadata(current)
                                != (before.get("metadata") or {})
                            ):
                                raise CloudUpdateError("词库恢复后校验失败")
                    self.ledger.db.execute(
                        "UPDATE cloud_update_candidates SET state='ROLLED_BACK', "
                        "rolled_back_at=?, result_json=?, apply_owner=NULL, "
                        "apply_started_at=NULL, rollback_owner=NULL, "
                        "rollback_started_at=NULL WHERE id=?",
                        (
                            _now(),
                            json.dumps({"recovered_after_interruption": True}),
                            row["id"],
                        ),
                    )
                else:
                    raise CloudUpdateError(f"未知候选类型：{kind}")
                self._audit(row["id"], "RECOVER_INTERRUPTED", "system", {
                    "kind": kind,
                })
                self.ledger.db.commit()
                recovered.append(str(row["id"]))
            except Exception as exc:
                self.ledger.db.rollback()
                self.recovery_errors.append(f"{row.get('id')}: {exc}")
        self._reconcile_pending_settings()
        return recovered

    def _reconcile_pending_settings(self) -> None:
        if self.finance_store is None:
            return
        try:
            reconcile_pending_policy_settings(
                self.ledger, self.finance_store
            )
        except Exception as exc:
            if self.ledger.db.in_transaction:
                self.ledger.db.rollback()
            self.recovery_errors.append(
                f"政策设置投影失败：{exc}"
            )

    def _audit(self, candidate_id: str, action: str, actor: str, detail: dict):
        return append_cloud_audit(
            self.ledger, candidate_id, action, actor, detail
        )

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
        started = False
        try:
            with _cloud_operation_locks(
                self.ledger.path, self.vocab_path, blocking=True
            ):
                if self.ledger.db.in_transaction:
                    raise CloudUpdateError(
                        "账本连接存在未提交事务，不能登记云端候选"
                    )
                started = True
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
                self._audit(candidate_id, "PROPOSE", actor, {
                    "kind": kind, "title": title,
                })
                self.ledger.db.commit()
                started = False
        except Exception:
            if started:
                self.ledger.db.rollback()
            raise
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
        started = False
        try:
            with _cloud_operation_locks(
                self.ledger.path, self.vocab_path, blocking=True
            ):
                if self.ledger.db.in_transaction:
                    raise CloudUpdateError(
                        "账本连接存在未提交事务，不能驳回云端候选"
                    )
                started = True
                row = self.get(candidate_id)
                if row["state"] != "PENDING":
                    raise CloudUpdateError(
                        f"候选状态不允许驳回：{row['state']}"
                    )
                cursor = self.ledger.db.execute(
                    "UPDATE cloud_update_candidates SET state='REJECTED', decided_at=?, "
                    "decided_by=?, reason=? WHERE id=? AND state='PENDING'",
                    (_now(), actor, reason, candidate_id),
                )
                if cursor.rowcount != 1:
                    raise CloudUpdateError("候选状态已发生变化，驳回未执行")
                self._audit(candidate_id, "REJECT", actor, {"reason": reason})
                self.ledger.db.commit()
                started = False
        except Exception:
            if started:
                self.ledger.db.rollback()
            raise
        return self.get(candidate_id)

    def confirm(self, candidate_id: str, *, actor: str) -> dict:
        if self.recovery_errors:
            raise CloudUpdateError("存在未完成的崩溃恢复任务，请先人工核对后再操作")
        try:
            with _cloud_operation_locks(
                self.ledger.path, self.vocab_path, blocking=True
            ):
                return self._confirm_locked(candidate_id, actor=actor)
        except _OperationBusy as exc:
            raise CloudUpdateError("另一项云端更新正在执行，请稍后重试") from exc

    def _confirm_locked(self, candidate_id: str, *, actor: str) -> dict:
        if self.recovery_errors:
            raise CloudUpdateError("存在未完成的崩溃恢复任务，请先人工核对后再操作")
        if self.ledger.db.in_transaction:
            raise CloudUpdateError(
                "账本连接存在未提交事务，不能确认云端候选"
            )
        row = self.get(candidate_id)
        if row["state"] != "PENDING":
            raise CloudUpdateError(f"候选状态不允许确认：{row['state']}")
        now = _now()
        validation = dict(row.get("validation") or {})
        if row["kind"] == "policy" and validation.get("blocking_errors"):
            raise CloudUpdateError(
                "政策解析存在阻断诊断，不能确认：" +
                "；".join(str(v) for v in validation["blocking_errors"])
            )
        validation.update({
            "review_state": "user-confirmed",
            "confirmed_by": actor,
            "confirmed_at": now,
        })
        if row["kind"] == "policy":
            self._assert_policy_baseline_current(row)
        elif row["kind"] == "law":
            self._assert_law_baseline_current(row)
        owner = f"{ulid()}-{os.getpid()}"
        cursor = self.ledger.db.execute(
            "UPDATE cloud_update_candidates SET state='APPLYING', decided_at=?, "
            "decided_by=?, apply_owner=?, apply_started_at=? "
            "WHERE id=? AND state='PENDING'",
            (now, actor, owner, now, candidate_id),
        )
        if cursor.rowcount != 1:
            self.ledger.db.rollback()
            raise CloudUpdateError("候选已被其他操作处理")
        self.ledger.db.commit()
        original_bytes = None
        original_semantic_bytes = None
        result = None
        committed_result = None
        compensation_ok = True
        try:
            self.ledger.db.execute("BEGIN IMMEDIATE")
            if row["kind"] == "policy":
                self._assert_policy_baseline_current(row)
            elif row["kind"] == "law":
                self._assert_law_baseline_current(row)
            if row["kind"] == "vocabulary":
                original_bytes = self.vocab_path.read_bytes()
                original_semantic_bytes = self._semantic_category_bytes()
            if row["kind"] == "policy":
                result = self._apply_policy(row["candidate"])
            elif row["kind"] == "law":
                result = self._apply_law(row)
            elif row["kind"] == "vocabulary":
                result = self._apply_vocabulary(row)
            else:
                raise CloudUpdateError(f"未知类型：{row['kind']}")
            persist_result = dict(result)
            if row["kind"] == "policy":
                persist_result["settings_sync_pending"] = True
            cursor = self.ledger.db.execute(
                "UPDATE cloud_update_candidates SET state='APPLIED', decided_at=?, "
                "decided_by=?, applied_at=?, result_json=?, validation_json=? "
                "WHERE id=? AND state='APPLYING' AND apply_owner=?",
                (now, actor, now,
                 json.dumps(persist_result, ensure_ascii=False, sort_keys=True),
                 json.dumps(validation, ensure_ascii=False, sort_keys=True),
                 candidate_id, owner),
            )
            if cursor.rowcount != 1:
                raise CloudUpdateError("应用所有权已失效，最终状态未提交")
            self._audit(candidate_id, "CONFIRM", actor, {"kind": row["kind"]})
            self._audit(candidate_id, "APPLY", actor, result)
            self.ledger.db.commit()
            committed_result = persist_result
        except Exception as exc:
            self.ledger.db.rollback()
            if original_bytes is not None:
                try:
                    self._write_bytes_atomic(original_bytes)
                    if original_semantic_bytes is not None:
                        self._write_bytes_atomic(
                            original_semantic_bytes,
                            self.semantic_categories_path,
                        )
                except Exception:
                    compensation_ok = False
            if compensation_ok:
                try:
                    cursor = self.ledger.db.execute(
                        "UPDATE cloud_update_candidates SET state='PENDING', "
                        "decided_at=NULL, decided_by=NULL, applied_at=NULL, "
                        "result_json='{}', apply_owner=NULL, apply_started_at=NULL "
                        "WHERE id=? AND state='APPLYING' AND apply_owner=?",
                        (candidate_id, owner),
                    )
                    if cursor.rowcount != 1:
                        raise CloudUpdateError("补偿回退所有权失效")
                    self.ledger.db.commit()
                except Exception:
                    self.ledger.db.rollback()
                    compensation_ok = False
            try:
                self._audit(candidate_id, "APPLY_ROLLBACK", "system", {
                    "error": str(exc)[:300],
                })
                self.ledger.db.commit()
            except Exception:
                self.ledger.db.rollback()
                compensation_ok = False
            if not compensation_ok:
                raise CloudUpdateError(
                    f"应用失败且自动恢复未完成，需要人工核对：{exc}"
                ) from exc
            raise CloudUpdateError(f"应用更新失败，状态已回退：{exc}") from exc
        if (
            committed_result is not None
            and committed_result.get("settings_sync_pending")
        ):
            self._finish_policy_settings_sync(
                candidate_id, committed_result, expected_state="APPLIED"
            )
        return self.get(candidate_id)

    def rollback(self, candidate_id: str, *, actor: str) -> dict:
        if self.recovery_errors:
            raise CloudUpdateError("存在未完成的崩溃恢复任务，请先人工核对后再操作")
        try:
            with _cloud_operation_locks(
                self.ledger.path, self.vocab_path, blocking=True
            ):
                return self._rollback_locked(candidate_id, actor=actor)
        except _OperationBusy as exc:
            raise CloudUpdateError("另一项云端更新正在执行，请稍后重试") from exc

    def _rollback_locked(self, candidate_id: str, *, actor: str) -> dict:
        if self.recovery_errors:
            raise CloudUpdateError("存在未完成的崩溃恢复任务，请先人工核对后再操作")
        if self.ledger.db.in_transaction:
            raise CloudUpdateError(
                "账本连接存在未提交事务，不能回滚云端候选"
            )
        row = self.get(candidate_id)
        if row["state"] != "APPLIED":
            raise CloudUpdateError(f"候选状态不允许回滚：{row['state']}")
        now = _now()
        owner = f"{ulid()}-{os.getpid()}"
        cursor = self.ledger.db.execute(
            "UPDATE cloud_update_candidates SET state='ROLLING_BACK', "
            "rollback_owner=?, rollback_started_at=? "
            "WHERE id=? AND state='APPLIED'",
            (owner, now, candidate_id),
        )
        if cursor.rowcount != 1:
            self.ledger.db.rollback()
            raise CloudUpdateError("候选已被其他操作处理")
        self.ledger.db.commit()
        original_bytes = None
        original_semantic_bytes = None
        committed_result = None
        try:
            self.ledger.db.execute("BEGIN IMMEDIATE")
            if row["kind"] == "vocabulary":
                original_bytes = self.vocab_path.read_bytes()
                original_semantic_bytes = self._semantic_category_bytes()
            if row["kind"] == "policy":
                result = self._rollback_policy(row)
            elif row["kind"] == "law":
                result = self._rollback_law(row)
            elif row["kind"] == "vocabulary":
                result = self._rollback_vocabulary(row)
            else:
                raise CloudUpdateError(f"未知类型：{row['kind']}")
            persist_result = dict(result)
            if row["kind"] == "policy":
                persist_result["settings_sync_pending"] = True
            cursor = self.ledger.db.execute(
                "UPDATE cloud_update_candidates SET state='ROLLED_BACK', "
                "rolled_back_at=?, result_json=?, rollback_owner=NULL, "
                "rollback_started_at=NULL "
                "WHERE id=? AND state='ROLLING_BACK' AND rollback_owner=?",
                (now, json.dumps(persist_result, ensure_ascii=False, sort_keys=True),
                 candidate_id, owner),
            )
            if cursor.rowcount != 1:
                raise CloudUpdateError("回滚所有权已失效")
            self._audit(candidate_id, "ROLLBACK", actor, result)
            self.ledger.db.commit()
            committed_result = persist_result
        except Exception as exc:
            self.ledger.db.rollback()
            compensation_ok = True
            if original_bytes is not None:
                try:
                    self._write_bytes_atomic(original_bytes)
                    if original_semantic_bytes is not None:
                        self._write_bytes_atomic(
                            original_semantic_bytes,
                            self.semantic_categories_path,
                        )
                except Exception:
                    compensation_ok = False
            if compensation_ok:
                try:
                    cursor = self.ledger.db.execute(
                        "UPDATE cloud_update_candidates SET state='APPLIED', "
                        "rollback_owner=NULL, rollback_started_at=NULL "
                        "WHERE id=? AND state='ROLLING_BACK' AND rollback_owner=?",
                        (candidate_id, owner),
                    )
                    if cursor.rowcount != 1:
                        raise CloudUpdateError("回滚补偿所有权失效")
                    self.ledger.db.commit()
                except Exception:
                    self.ledger.db.rollback()
                    compensation_ok = False
            try:
                self._audit(candidate_id, "ROLLBACK_REVERSED", "system", {
                    "error": str(exc)[:300],
                })
                self.ledger.db.commit()
            except Exception:
                self.ledger.db.rollback()
                compensation_ok = False
            if not compensation_ok:
                raise CloudUpdateError(
                    f"回滚失败且自动恢复未完成，需要人工核对：{exc}"
                ) from exc
            raise CloudUpdateError(f"回滚失败，原状态未变：{exc}") from exc
        if (
            committed_result is not None
            and committed_result.get("settings_sync_pending")
        ):
            self._finish_policy_settings_sync(
                candidate_id, committed_result, expected_state="ROLLED_BACK"
            )
        return self.get(candidate_id)

    def _apply_policy(self, candidate: dict) -> dict:
        pack = candidate.get("pack") if isinstance(candidate, dict) else None
        if not isinstance(pack, dict):
            raise CloudUpdateError("政策候选缺 pack")
        remember_policy_settings_baseline(self.ledger, self.finance_store)
        store = PolicyPackStore(self.ledger)
        proposed = store.propose(
            pack, source="cloud-api", actor="cloud-model", commit=False
        )
        candidate_id = proposed.get("id") if isinstance(proposed, dict) else proposed
        confirmed = store.confirm(
            candidate_id, by="云端更新确认", commit=False
        )
        pack_id = str(confirmed.get("pack_id") or pack.get("pack_id") or "")
        if not pack_id:
            raise CloudUpdateError("确认后没有找到生效政策包")
        written_rules = list(confirmed.get("rules") or [])
        applied_rules = []
        for item in written_rules:
            rule_row = self.ledger.db.execute(
                "SELECT rule_id, version, pack_id, status, effective_from, effective_to "
                "FROM rules WHERE rule_id=? AND version=? AND pack_id=?",
                (
                    RULE_ID_BY_KIND.get(str(item.get("kind") or ""),
                                        str(item.get("rule_id") or "")),
                    int(item.get("version") or 0),
                    pack_id,
                ),
            ).fetchone()
            if rule_row:
                applied_rules.append(dict(rule_row))
        return {
            "policy_candidate_id": candidate_id,
            "pack_id": pack_id,
            "applied": bool(confirmed.get("applied")),
            "applied_rules": applied_rules,
            "application_id": str(confirmed.get("application_id") or ""),
        }

    def _assert_policy_baseline_current(self, row: dict) -> None:
        pack = (row.get("candidate") or {}).get("pack") or {}
        affected = {
            str(item.get("rule_id") or "")
            for item in pack.get("rules") or []
            if isinstance(item, dict) and str(item.get("rule_id") or "")
        }
        before = [
            item for item in (row.get("before") or {}).get("rules", [])
            if str(item.get("rule_id") or "") in affected
        ]
        current = [
            item for item in _policy_snapshot(self.ledger)
            if str(item.get("rule_id") or "") in affected
        ]
        def fingerprint(items):
            return sorted(
                json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
                for item in items
            )
        if fingerprint(before) != fingerprint(current):
            raise CloudUpdateError(
                "政策候选建立后现行规则已变化，请重新生成候选并确认"
            )

    def _rollback_policy(self, row: dict) -> dict:
        result = dict(row.get("result") or {})
        pack_id = str(result.get("pack_id") or "")
        if not pack_id:
            raise CloudUpdateError("候选没有关联政策包")
        application_id = str(result.get("application_id") or "")
        if not application_id:
            raise CloudUpdateError(
                "缺少政策应用代次凭据，拒绝自动回滚"
            )
        store = PolicyPackStore(self.ledger)
        active = store.active_pack() or {}
        if str(active.get("pack_id") or "") != pack_id:
            raise CloudUpdateError(
                "存在更晚生效的政策包，请先按后进先出顺序回滚"
            )
        reversal = store.reverse_application(
            pack_id,
            by="云端回滚",
            commit=False,
            expected_rules=list(result.get("applied_rules") or []),
            expected_application_id=application_id,
            allow_rolling_back_candidate_id=str(row.get("id") or ""),
        )
        current_active = store.active_pack() or {}
        return {
            "pack_id": pack_id,
            "restored_rules": list(reversal.get("rules") or []),
            "rolled_back_rule_ids": [pack_id],
            "restored_active_pack": str(
                current_active.get("pack_id") or ""
            ),
        }

    def _sync_tax_settings(self):
        sync_tax_settings_projection(self.ledger, self.finance_store)

    def _finish_policy_settings_sync(
        self,
        candidate_id: str,
        result: dict,
        *,
        expected_state: str,
    ) -> None:
        if self.finance_store is None or not result.get("settings_sync_pending"):
            return
        pending_row = self.ledger.db.execute(
            "SELECT value FROM schema_meta "
            "WHERE key='policy_settings_sync_pending'"
        ).fetchone()
        pending_token = str(pending_row["value"]) if pending_row else ""
        try:
            self._sync_tax_settings()
        except Exception as exc:
            self.recovery_errors.append(
                f"{candidate_id}: 政策已落库，但设置同步失败：{exc}"
            )
            return
        updated = dict(result)
        updated["settings_sync_pending"] = False
        try:
            if pending_token:
                self.ledger.db.execute(
                    "DELETE FROM schema_meta "
                    "WHERE key='policy_settings_sync_pending' AND value=?",
                    (pending_token,),
                )
            cursor = self.ledger.db.execute(
                "UPDATE cloud_update_candidates SET result_json=? "
                "WHERE id=? AND state=?",
                (
                    json.dumps(updated, ensure_ascii=False, sort_keys=True),
                    candidate_id,
                    expected_state,
                ),
            )
            if cursor.rowcount == 1:
                self._audit(candidate_id, "SETTINGS_SYNC", "system", {
                    "state": expected_state,
                })
                self.ledger.db.commit()
            else:
                self.ledger.db.rollback()
        except Exception as exc:
            self.ledger.db.rollback()
            self.recovery_errors.append(
                f"{candidate_id}: 设置已同步但清理待办标记失败：{exc}"
            )

    def _apply_law(self, row: dict) -> dict:
        changes = row["candidate"].get("changes") or []
        updated = []
        for change in changes:
            ref = change["reference_id"]
            if change["operation"] == "retire":
                cursor = self.ledger.db.execute(
                    "UPDATE legal_references SET status='RETIRED', version=version+1, "
                    "updated_at=? WHERE reference_id=? AND status='ACTIVE' "
                    "AND doc_no=?",
                    (_now(), ref, str(change.get("doc_no") or "")),
                )
                if cursor.rowcount != 1:
                    raise CloudUpdateError(
                        f"法规 {ref} 不存在，不能执行退役"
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
        after_versions = {}
        for ref in updated:
            row = next((item for item in _legal_snapshot(self.ledger)
                        if item["reference_id"] == ref), None)
            after_versions[ref] = {
                "version": int(row["version"] or 0) if row else 0,
                "status": str(row["status"] or "") if row else "",
                "after": row,
            }
        return {"reference_ids": updated, "after_versions": after_versions}

    def _assert_law_baseline_current(self, row: dict) -> None:
        before_rows = {
            item["reference_id"]: item
            for item in (row.get("before") or {}).get("references", [])
        }
        current_rows = {
            item["reference_id"]: item for item in _legal_snapshot(self.ledger)
        }
        for change in (row.get("candidate") or {}).get("changes") or []:
            ref = change["reference_id"]
            before = before_rows.get(ref)
            if before is None or "existed" not in before:
                raise CloudUpdateError(
                    f"法规 {ref} 缺少是否存在基线证据，请重新生成候选"
                )
            current = current_rows.get(ref)
            if not before.get("existed") and current is not None:
                raise CloudUpdateError(f"法规 {ref} 已发生变化，请重新生成候选")
            if before.get("existed"):
                if current is None or any(
                    current.get(field) != before.get(field)
                    for field in ("version", "status", "doc_no", "title", "summary")
                ):
                    raise CloudUpdateError(f"法规 {ref} 已发生变化，请重新生成候选")

    def _rollback_law(self, row: dict) -> dict:
        before_rows = {item["reference_id"]: item
                       for item in (row.get("before") or {}).get("references", [])}
        expected_versions = (row.get("result") or {}).get("after_versions") or {}
        if not expected_versions:
            raise CloudUpdateError("缺少法规应用后版本快照，无法安全回滚")
        restored = []
        for change in row["candidate"].get("changes") or []:
            ref = change["reference_id"]
            before = before_rows.get(ref)
            if before is None or "existed" not in before:
                raise CloudUpdateError(
                    f"法规 {ref} 缺少应用前存在性凭据，拒绝回滚"
                )
            current = self.ledger.db.execute(
                "SELECT version FROM legal_references WHERE reference_id=?",
                (ref,),
            ).fetchone()
            expected = expected_versions.get(ref) or {}
            if current is None or int(current["version"] or 0) != int(
                expected.get("version") or 0
            ):
                raise CloudUpdateError(
                    f"法规 {ref} 已被后续更新修改，请先回滚后续更新"
                )
            if not before.get("existed"):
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
                        before.get("updated_at") or _now(), ref,
                    ),
                )
            restored.append(ref)
        return {"reference_ids": restored}

    def _apply_vocabulary(self, row: dict) -> dict:
        resource = (row.get("before") or {}).get("resource") or {}
        resource_path = str(resource.get("path") or "").strip()
        if not resource_path:
            raise CloudUpdateError("词库候选缺少原始资源身份，拒绝应用")
        if Path(resource_path).resolve() != self.vocab_path:
            raise CloudUpdateError(
                "词库候选绑定的资源文件与当前 Store 不一致，拒绝应用"
            )
        doc = _json_load(self.vocab_path, [])
        records = (
            doc.get("科目", doc.get("accounts", []))
            if isinstance(doc, dict) else doc
        )
        records = [item for item in records if isinstance(item, dict)]
        baseline_records = copy.deepcopy(records)
        by_id = {str(item.get("id")): item for item in records}
        changes = row["candidate"].get("changes") or []
        before_by_id = {
            str(item.get("id")): item
            for item in (row.get("before") or {}).get("records", [])
        }
        for change in changes:
            rid = str(change["record_id"])
            record = by_id.get(rid)
            if record is None:
                raise CloudUpdateError(f"词库记录已不存在：{rid}")
            original = before_by_id.get(rid)
            if original is None:
                raise CloudUpdateError(f"缺少词库候选基线记录：{rid}")
            original_metadata = original.get("metadata") or {}
            expected_request_id = str(
                original_metadata.get("cloud_update_request_id") or ""
            )
            current_request_id = str(
                record.get("cloud_update_request_id") or ""
            )
            if (
                int(record.get("version") or 2) != int(original.get("version") or 2)
                or _normalize_terms(record.get("layer2"))
                != _normalize_terms(original.get("layer2"))
                or _normalize_terms(record.get("layer3"))
                != _normalize_terms(original.get("layer3"))
                or _managed_vocab_metadata(record) != original_metadata
            ):
                raise CloudUpdateError(
                    f"词库记录 {rid} 已发生变化，请重新生成并确认更新候选"
                )
            record["layer2"] = list(change["layer2"])
            record["layer3"] = list(change["layer3"])
            record["version"] = int(record.get("version") or 2) + 1
            record["updated_at"] = _now()
            record["updated_by"] = "cloud-update-confirmed"
            record["reviewed"] = True
            record["review_status"] = "approved"
            record["reviewed_by"] = "cloud-update-user-confirmed"
            record["reviewed_at"] = _now()
            record["cloud_update_request_id"] = str(row.get("id") or "")
        conflicts = _vocab_new_owner_conflicts(
            baseline_records, records
        )
        if conflicts:
            raise CloudUpdateError("；".join(conflicts[:5]))
        self._write_vocab_and_digest(doc)
        return {
            "record_ids": [change["record_id"] for change in changes],
            "sha256": hashlib.sha256(self.vocab_path.read_bytes()).hexdigest(),
            "after_records": [
                copy.deepcopy(by_id[str(change["record_id"])])
                for change in changes
            ],
        }

    def _rollback_vocabulary(self, row: dict) -> dict:
        resource = (row.get("before") or {}).get("resource") or {}
        resource_path = str(resource.get("path") or "").strip()
        if not resource_path:
            raise CloudUpdateError("词库任务缺少原始资源身份，拒绝回滚")
        if Path(resource_path).resolve() != self.vocab_path:
            raise CloudUpdateError(
                "词库任务绑定的资源文件与当前 Store 不一致，拒绝回滚"
            )
        doc = _json_load(self.vocab_path, [])
        records = (
            doc.get("科目", doc.get("accounts", []))
            if isinstance(doc, dict) else doc
        )
        records = [item for item in records if isinstance(item, dict)]
        by_id = {str(item.get("id")): item for item in records}
        owner_errors_before = set(_vocab_owner_conflicts(records))
        before = {
            str(item["id"]): item
            for item in (row.get("before") or {}).get("records", [])
        }
        after = {
            str(item["id"]): item
            for item in (row.get("result") or {}).get("after_records", [])
        }
        changes = [c for c in (row["candidate"].get("changes") or []) if isinstance(c, dict)]
        change_ids = [str(c.get("record_id")) for c in changes]
        if (
            not change_ids or len(change_ids) != len(set(change_ids))
            or set(change_ids) != set(before) or set(change_ids) != set(after)
        ):
            raise CloudUpdateError("词库回滚快照集合不完整，拒绝恢复")
        for change in changes:
            rid = str(change["record_id"])
            current = by_id.get(rid)
            expected = after.get(rid)
            if current is None:
                raise CloudUpdateError(f"词库记录已不存在，无法回滚：{rid}")
            if not expected:
                raise CloudUpdateError(
                    f"词库任务缺少应用后快照，不能确认归属：{rid}"
                )
            if (
                int(current.get("version") or 2) != int(expected.get("version") or 2)
                or _normalize_terms(current.get("layer2")) != expected["layer2"]
                or _normalize_terms(current.get("layer3")) != expected["layer3"]
                or _managed_vocab_metadata(current)
                != _managed_vocab_metadata(expected)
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
            for key in (
                "reviewed", "review_status", "reviewed_by", "reviewed_at",
                "updated_at", "updated_by", "cloud_update_request_id",
            ):
                current.pop(key, None)
            current.update(old.get("metadata") or {})
        new_owner_errors = [
            message for message in _vocab_owner_conflicts(records)
            if message not in owner_errors_before
        ]
        if new_owner_errors:
            raise CloudUpdateError(
                "词库回滚会引入新的归属冲突："
                + "；".join(new_owner_errors[:5])
            )
        self._write_vocab_and_digest(doc)
        return {
            "record_ids": [change["record_id"]
                           for change in row["candidate"].get("changes") or []],
            "sha256": hashlib.sha256(self.vocab_path.read_bytes()).hexdigest(),
        }

    def _write_vocab_atomic(self, doc: Any):
        data = (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        self._write_bytes_atomic(data)

    def _write_vocab_and_digest(self, doc: Any) -> None:
        original_vocab = self.vocab_path.read_bytes()
        original_categories = self._semantic_category_bytes()
        self._write_vocab_atomic(doc)
        try:
            self._sync_semantic_vocab_digest(_vocab_records(doc))
        except Exception:
            self._write_bytes_atomic(original_vocab)
            if original_categories is not None:
                self._write_bytes_atomic(
                    original_categories, self.semantic_categories_path
                )
            raise

    def _write_bytes_atomic(self, data: bytes, path: Path | str | None = None):
        target = Path(path) if path is not None else self.vocab_path
        temp = target.with_name(f".{target.name}.{ulid()[:8]}.tmp")
        try:
            temp.write_bytes(data)
            os.replace(temp, target)
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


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
        affected_rule_ids = {
            str(rule.get("rule_id") or "")
            for rule in (candidate.get("pack") or {}).get("rules") or []
            if isinstance(rule, dict) and str(rule.get("rule_id") or "")
        }
        current_rules = [
            row for row in _policy_snapshot(store.ledger)
            if str(row.get("rule_id") or "") in affected_rule_ids
        ]
        diff = {
            "current": current_rules,
            "proposed": candidate["pack"].get("rules") or [],
        }
        before = {"rules": current_rules}
    elif kind == "law":
        candidate, validation, context = _law_candidate(cloud_output)
        before_refs = _legal_snapshot(store.ledger)
        diff = {
            "before": before_refs,
            "changes": candidate["changes"],
        }
        before_map = {item["reference_id"]: item for item in before_refs}
        before = {"references": [
            ({**before_map[change["reference_id"]], "existed": True}
             if change["reference_id"] in before_map else
             {"reference_id": change["reference_id"], "existed": False})
            for change in candidate["changes"]
        ]}
    else:
        candidate, validation, context = _vocab_candidate(
            cloud_output, store.vocab_path
        )
        diff = {
            "before": context["before"],
            "after": context["after"],
        }
        before = {
            "records": context["before"],
            "resource": context.get("resource") or {},
        }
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
