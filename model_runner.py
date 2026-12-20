#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
model_runner.py - 内嵌llama-server模型运行器
从WangcaiOfficeAssistant移植，支持Qwen3.5 2B模型本地推理
"""

import hashlib
import json
import re
import subprocess
import time
import requests
import threading
import os
import sys
from pathlib import Path
from typing import Optional, Dict, Any
from dataclasses import dataclass

from account_catalog import (
    default_catalog_path,
    enrich_vocab_records,
    is_approved_semantic_record,
    layer3_conflict_note,
    layer_words,
    load_account_catalog,
    semantic_records_digest,
    validate_account_catalog,
)


PLATFORM_BRAND_ONLY_TERMS = {
    "抖音", "抖店", "巨量百应", "精选联盟", "巨量星图", "巨量千川", "dou+",
    "快手", "快手小店", "快分销", "磁力聚星", "磁力金牛",
    "微信视频号", "视频号", "微信小店", "优选联盟", "腾讯互选", "互选广告",
    "小红书", "蒲公英", "聚光", "薯条",
    "哔哩哔哩", "b站", "花火",
    "淘宝直播", "热浪引擎", "淘宝联盟", "阿里妈妈", "万相台",
}
PLATFORM_CONTEXT_TERMS = PLATFORM_BRAND_ONLY_TERMS | {
    "平台", "小店", "直播", "结算单", "货款到账", "店铺",
}
DETAIL_ALIASES = {
    "5602": {"水电费"},
}


class SemanticModelError(RuntimeError):
    """The local model failed, so the UI can show a real diagnosis."""


def _is_industry_template_category(name: str, info: Optional[dict] = None) -> bool:
    text = str(name or "").strip()
    if text.startswith("行业模板·") or text.startswith("行业模板"):
        return True
    info = info or {}
    return bool(info.get("industry_template") or info.get("kind") == "industry_template")


def format_match_details(match: Dict[str, Any]) -> str:
    """Format rule evidence and model rationale for the UI."""
    record = match.get("record", match)
    subject = record.get("subject", "")
    code = str(record.get("code", "")).strip()
    display_subject = (
        f"{code} {subject}" if code and not subject.startswith(f"{code} ") else subject
    )
    match_type = match.get("match_type", record.get("match_type", ""))
    if match_type == "ai_suggested":
        rule_category = match.get("rule_category", record.get("rule_category", ""))
        rule_basis = match.get("rule_basis", record.get("rule_basis", ""))
        reason = match.get(
            "recommendation_reason", record.get("recommendation_reason", "")
        )
        manual_review = match.get(
            "review_message", record.get("review_message", "")
        ) if match.get(
            "manual_review_required", record.get("manual_review_required", False)
        ) else ""
        details = (
            f"模型推荐科目：{display_subject}\n"
            f"规则词库分类：{rule_category}\n"
            f"规则依据：{rule_basis}\n"
            f"模型推荐理由：{reason}"
        )
        if manual_review:
            details += f"\n人工拆分复核：{manual_review}"
        return details

    matched_word = match.get("matched_word", record.get("matched_word", ""))
    score = match.get("score", record.get("score", 0))
    rule_basis = (
        record.get("logic")
        or record.get("distinction_rule")
        or record.get("law")
        or "明确词库规则命中"
    )
    return (
        f"科目：{display_subject}\n"
        f"匹配词：{matched_word}\n"
        f"匹配类型：{match_type} | 置信度：{score:.1f}\n"
        f"规则依据：{rule_basis}"
    )


@dataclass
class ModelConfig:
    """模型配置"""
    name: str
    model_path: Path
    host: str = "127.0.0.1"
    port: int = 18083
    context_size: int = 12288
    threads: int = 4
    batch_size: int = 512
    ubatch_size: int = 128
    cache_prompt: bool = True
    cache_reuse: int = 0
    max_tokens: int = 256
    temperature: float = 0.0
    prefer_gpu: bool = True
    gpu_layers: str = "all"
    flash_attention: str = "auto"
    reasoning: bool = False
    startup_timeout: int = 120


CHAT_TEMPLATE_SAFETY_TOKENS = 16


class LlamaServerRunner:
    """
    llama.cpp服务器运行器
    自动管理服务器进程，支持健康检查和推理请求
    """

    def __init__(self, config: ModelConfig, server_path: Path,
                 cuda_server_path: Optional[Path] = None,
                 log_path: Optional[Path] = None):
        self.config = config
        self.server_path = Path(server_path)
        self.cpu_server_path = Path(server_path)
        self.cuda_server_path = Path(cuda_server_path) if cuda_server_path else None
        self.process: Optional[subprocess.Popen] = None
        self._startup_lock = threading.Lock()
        self._health_checked = False
        self._context_mismatch = False
        self._stop_event = threading.Event()
        self.selected_backend = "not_started"
        self.last_error = ""
        self._log_handle = None
        self.log_path = Path(log_path) if log_path else (
            self.cpu_server_path.parent.parent / "llama-server.log"
        )

    @property
    def backend_label(self) -> str:
        if self.selected_backend == "cuda":
            return "CUDA GPU全卸载"
        if self.selected_backend == "cpu":
            return "CPU后备"
        if self.selected_backend == "existing":
            return "已运行模型服务"
        return "尚未启动"

    def health_check(self) -> bool:
        """检查服务器健康状态，并确认端口上运行的是当前模型。"""
        self._context_mismatch = False
        try:
            response = requests.get(
                f"http://{self.config.host}:{self.config.port}/health",
                timeout=2
            )
            if response.status_code != 200:
                self._health_checked = False
                return False
            models = requests.get(
                f"http://{self.config.host}:{self.config.port}/v1/models",
                timeout=2,
            )
            models.raise_for_status()
            available = {
                str(row.get("id") or row.get("model") or row.get("name") or "")
                for row in models.json().get("data", models.json().get("models", []))
            }
            self._health_checked = self.config.name in available
            if self._health_checked:
                try:
                    props = requests.get(
                        f"http://{self.config.host}:{self.config.port}/props",
                        timeout=2,
                    )
                    if not props.ok:
                        raise requests.RequestException(f"HTTP {props.status_code}")
                    payload = props.json()
                    n_ctx = (
                        payload.get("default_generation_settings", {}).get("n_ctx")
                        or payload.get("n_ctx")
                    )
                    if not n_ctx:
                        raise ValueError("服务未返回 n_ctx")
                    if int(n_ctx) < int(self.config.context_size):
                        self._context_mismatch = True
                        self.last_error = (
                            f"已运行的{self.config.name}上下文为{int(n_ctx)}，"
                            f"需要至少{self.config.context_size}；"
                            "请关闭旧模型服务后重新启动本软件"
                        )
                        self._health_checked = False
                        return False
                except (requests.RequestException, ValueError, TypeError):
                    self._context_mismatch = True
                    self.last_error = "已运行的模型服务无法确认上下文大小，拒绝复用"
                    self._health_checked = False
                    return False
                self._context_mismatch = False
            if self._health_checked and self.process is None:
                self.selected_backend = "existing"
            return self._health_checked
        except (requests.RequestException, ValueError, TypeError):
            self._health_checked = False
            return False

    def ensure_ready(self, timeout: int = 120) -> bool:
        """确保服务器已启动并就绪"""
        if self.health_check():
            return True
        if self._context_mismatch:
            return False

        with self._startup_lock:
            # 双重检查
            if self.health_check():
                return True
            if self._context_mismatch:
                return False

            errors = []
            candidates = self._backend_candidates()
            per_backend_timeout = max(15.0, timeout / max(1, len(candidates)))

            for backend, server_path in candidates:
                if self._stop_event.is_set():
                    self.last_error = "模型启动已取消"
                    return False
                try:
                    self._start_server(server_path, backend)
                except Exception as exc:
                    errors.append(f"{backend}: {exc}")
                    continue

                start_time = time.time()
                while time.time() - start_time < per_backend_timeout:
                    if self._stop_event.is_set():
                        self._terminate_process()
                        self.last_error = "模型启动已取消"
                        return False
                    if self.health_check():
                        self.last_error = ""
                        return True
                    if self.process and self.process.poll() is not None:
                        errors.append(
                            f"{backend}: 服务异常退出，代码 {self.process.returncode}"
                        )
                        break
                    time.sleep(0.5)
                else:
                    errors.append(f"{backend}: 启动超时")

                self._terminate_process()

            self.selected_backend = "failed"
            self.last_error = "; ".join(errors) or "没有可用的llama-server运行库"
            return False

    def _backend_candidates(self):
        """Return GPU-first runtimes, with the CPU runtime as a fallback."""
        candidates = []
        if self.config.prefer_gpu and self._cuda_runtime_available():
            candidates.append(("cuda", self.cuda_server_path))
        candidates.append(("cpu", self.cpu_server_path))
        return candidates

    def _cuda_runtime_available(self) -> bool:
        if not self.cuda_server_path or not self.cuda_server_path.exists():
            return False
        try:
            completed = subprocess.run(
                [str(self.cuda_server_path), "--list-devices"],
                cwd=str(self.cuda_server_path.parent),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                timeout=15,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            return completed.returncode == 0 and "CUDA" in completed.stdout
        except (OSError, subprocess.SubprocessError):
            return False

    def _start_server(self, server_path: Path, backend: str):
        """启动llama-server进程"""
        self._context_mismatch = False
        if self.process and self.process.poll() is None:
            return  # 已在运行

        if not server_path.exists():
            raise RuntimeError(f"llama-server not found: {server_path}")

        if not self.config.model_path.exists():
            raise RuntimeError(f"model not found: {self.config.model_path}")

        cmd = [
            str(server_path),
            "--model", str(self.config.model_path),
            "--host", self.config.host,
            "--port", str(self.config.port),
            "--ctx-size", str(self.config.context_size),
            "--threads", str(self.config.threads),
            "-np", "1",  # 并行处理数量
            "--no-webui",
            "--alias", self.config.name,
            "--batch-size", str(self.config.batch_size),
            "--ubatch-size", str(self.config.ubatch_size),
            "--flash-attn", self.config.flash_attention,
            "--reasoning", "on" if self.config.reasoning else "off",
            "--reasoning-budget", "-1" if self.config.reasoning else "0",
        ]

        if backend == "cuda":
            cmd.extend(["--gpu-layers", str(self.config.gpu_layers)])

        if self.config.cache_prompt:
            cmd.append("--cache-prompt")

        if self.config.cache_reuse > 0:
            cmd.extend(["--cache-reuse", str(self.config.cache_reuse)])

        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._close_log()
        self._log_handle = open(self.log_path, "a", encoding="utf-8")
        self._log_handle.write(
            f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] starting backend={backend}\n"
        )
        self._log_handle.flush()

        popen_kwargs = {
            "cwd": str(server_path.parent),
            "stdout": self._log_handle,
            "stderr": subprocess.STDOUT,
        }

        # Windows特定：隐藏控制台窗口
        if sys.platform == "win32":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            self.process = subprocess.Popen(
                cmd,
                startupinfo=startupinfo,
                creationflags=subprocess.CREATE_NO_WINDOW,
                **popen_kwargs,
            )
        else:
            self.process = subprocess.Popen(
                cmd,
                **popen_kwargs,
            )
        self.server_path = server_path
        self.selected_backend = backend

    def _close_log(self):
        if self._log_handle:
            try:
                self._log_handle.close()
            except OSError:
                pass
            self._log_handle = None

    def _terminate_process(self):
        if self.process and self.process.poll() is None:
            try:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=2)
            except OSError:
                try:
                    self.process.kill()
                except OSError:
                    pass
        self.process = None
        self._health_checked = False
        self._close_log()

    def stop_server(self):
        """停止服务器进程"""
        self._stop_event.set()
        self._terminate_process()
        self.selected_backend = "stopped"

    def count_prompt_tokens(self, prompt: str) -> int:
        """Render the exact chat template, then count its real tokens."""
        try:
            template_response = requests.post(
                f"http://{self.config.host}:{self.config.port}/apply-template",
                json={
                    "messages": [{"role": "user", "content": str(prompt)}],
                },
                timeout=5,
            )
            if not template_response.ok:
                raise RuntimeError(
                    f"模板 HTTP {template_response.status_code}："
                    f"{template_response.text.strip()[:300]}"
                )
            templated = template_response.json().get("prompt")
            if not isinstance(templated, str):
                raise ValueError("apply-template 响应缺少 prompt 字符串")
            response = requests.post(
                f"http://{self.config.host}:{self.config.port}/tokenize",
                json={
                    "content": templated,
                    "add_special": True,
                    "parse_special": True,
                },
                timeout=5,
            )
            if not response.ok:
                raise RuntimeError(
                    f"HTTP {response.status_code}："
                    f"{response.text.strip()[:300]}"
                )
            payload = response.json()
            tokens = payload.get("tokens")
            if not isinstance(tokens, list):
                raise ValueError("响应缺少 tokens 数组")
            return len(tokens)
        except Exception as exc:
            raise RuntimeError(
                f"无法从本地模型服务确认提示词 token 数，已停止请求：{exc}"
            ) from exc

    def complete(self, prompt: str, max_tokens: Optional[int] = None,
                 temperature: Optional[float] = None) -> Dict[str, Any]:
        """
        发送补全请求

        Args:
            prompt: 提示文本
            max_tokens: 最大token数（覆盖配置）
            temperature: 温度参数（覆盖配置）

        Returns:
            包含text和elapsed_seconds的字典
        """
        if not self.ensure_ready():
            raise RuntimeError(self.last_error or "llama-server is not ready")

        max_tokens = self.config.max_tokens if max_tokens is None else max_tokens
        if type(max_tokens) is not int or max_tokens <= 0:
            raise ValueError("max_tokens 必须是正整数")
        temperature = self.config.temperature if temperature is None else temperature
        prompt_tokens = self.count_prompt_tokens(prompt)
        available_tokens = (
            int(self.config.context_size)
            - max_tokens
            - CHAT_TEMPLATE_SAFETY_TOKENS
        )
        if prompt_tokens > available_tokens:
            raise RuntimeError(
                f"提示词为{prompt_tokens} tokens，输出预留{max_tokens}，"
                f"模板安全余量{CHAT_TEMPLATE_SAFETY_TOKENS}，"
                f"超过模型上下文{self.config.context_size}；已停止请求"
            )

        payload = {
            "model": self.config.name,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": temperature,
            "top_p": 0.8,
            "max_tokens": max_tokens,
            "stream": False
        }

        start_time = time.time()
        try:
            response = requests.post(
                f"http://{self.config.host}:{self.config.port}/v1/chat/completions",
                json=payload,
                timeout=120
            )
            if not response.ok:
                detail = response.text.strip().replace("\n", " ")[:800]
                raise RuntimeError(
                    f"模型服务返回HTTP {response.status_code}：{detail or '未提供错误详情'}"
                )
            result = response.json()
            choice = result.get("choices", [{}])[0]
            text = choice.get("message", {}).get("content", "")
            elapsed = time.time() - start_time
            return {
                "text": text,
                "finish_reason": choice.get("finish_reason", ""),
                "elapsed_seconds": elapsed,
            }
        except Exception as e:
            raise RuntimeError(f"Model request failed: {e}")

    def __del__(self):
        """析构时自动停止服务器"""
        # 在析构时停止服务器，确保子进程被清理
        try:
            self.stop_server()
        except Exception:
            # 析构函数中不应该抛出异常
            pass


_LAYER_RANK = {"exact": 3, "layer2": 2, "layer3": 1}
MAX_PROMPT_CATEGORIES = 90
MAX_PROMPT_CHARS = 5000
MAX_PROMPT_USER_CHARS = 1200
MAX_PROMPT_TOTAL_CHARS = 9500


def _serialized_matcher_call(method):
    def wrapper(self, *args, **kwargs):
        with self._state_lock:
            return method(self, *args, **kwargs)
    return wrapper


def _prompt_tags_for(info: Dict[str, Any]) -> list:
    return [str(t).strip() for t in (info or {}).get("tags", []) if str(t).strip()]


def _model_usable_category(name: str, info: Optional[dict] = None) -> bool:
    """Only categories that can yield a real account belong in the AI prompt."""
    info = info or {}
    if _is_industry_template_category(name, info):
        return False
    if str(info.get("dimension") or "") in {
        "template", "industry", "industry_detail", "disambiguation",
    }:
        return False
    return any(str(subject).strip() for subject in info.get("subjects", []))


def _parse_ai_json_array(response_text: str) -> list:
    """Decode one strict JSON array and reject malformed/duplicate contracts."""
    text = str(response_text or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == "```":
            lines = lines[1:-1]
        else:
            lines = lines[1:]
        text = "\n".join(lines).strip()
    if not text.startswith("["):
        raise SemanticModelError("本地模型返回格式无法解析：顶层必须是JSON数组")

    def reject_duplicate_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"重复字段：{key}")
            result[key] = value
        return result

    try:
        value, end = json.JSONDecoder(
            object_pairs_hook=reject_duplicate_keys
        ).raw_decode(text)
    except (json.JSONDecodeError, ValueError) as exc:
        raise SemanticModelError(f"本地模型返回格式无法解析：{exc}") from exc
    if text[end:].strip():
        raise SemanticModelError("本地模型返回格式无法解析：JSON数组后存在多余内容")
    if not isinstance(value, list):
        raise SemanticModelError("本地模型返回格式不正确：结果不是JSON数组")
    required = ("category", "subject", "rule_basis", "reason")
    for index, item in enumerate(value, start=1):
        if not isinstance(item, dict):
            raise SemanticModelError(f"本地模型返回格式不正确：第{index}项不是对象")
        missing = [
            field for field in required
            if not isinstance(item.get(field), str) or not item.get(field, "").strip()
        ]
        if missing:
            raise SemanticModelError(
                f"本地模型返回格式不正确：第{index}项缺少有效字段"
                + "、".join(missing)
            )
    return value


class SemanticMatcher:
    """
    语义匹配器 - 使用本地Qwen模型进行语义理解
    整合AccountingDemo的匹配逻辑和本地模型推理
    """

    def __init__(self, runner: LlamaServerRunner, vocab_library: Path,
                 semantic_categories: Path, account_catalog: Optional[Path] = None):
        self.runner = runner
        self.vocab_library_path = Path(vocab_library)
        self.semantic_categories_path = Path(semantic_categories)
        self.account_catalog_path = (
            Path(account_catalog)
            if account_catalog is not None else default_catalog_path()
        )
        self.account_catalog = load_account_catalog(self.account_catalog_path)
        self._state_lock = threading.RLock()
        self.vocab_library, self.semantic_categories, self._rule_preference, \
            self._ambiguous_rule_triggers, catalog_snapshot = self._load_snapshot(
                self.vocab_library_path, self.semantic_categories_path
            )
        if catalog_snapshot is not None:
            self.account_catalog = catalog_snapshot

    @_serialized_matcher_call
    def reload(self):
        """Reload a confirmed cloud vocabulary update without restarting."""
        try:
            new_vocab, new_categories, new_preference, new_ambiguous, new_catalog = (
                self._load_snapshot(
                    self.vocab_library_path,
                    self.semantic_categories_path,
                    previous_categories=self.semantic_categories,
                )
            )
        except SemanticModelError as exc:
            text = str(exc)
            if "保留原配置" not in text:
                raise SemanticModelError(text + "，已保留原配置") from exc
            raise
        except Exception as exc:
            raise SemanticModelError(
                f"词库或语义分类更新失败，已保留原配置：{exc}"
            ) from exc
        # Publish one complete snapshot only after every component and
        # cross-file invariant has been validated.
        self.vocab_library = new_vocab
        self.semantic_categories = new_categories
        self._rule_preference = new_preference
        self._ambiguous_rule_triggers = new_ambiguous
        self.account_catalog = new_catalog
        return len(self.vocab_library)

    def _load_snapshot(
        self,
        vocab_path: Path,
        categories_path: Path,
        *,
        previous_categories: Optional[dict] = None,
    ):
        paths = [vocab_path, categories_path]
        if self.account_catalog_path is not None:
            paths.append(self.account_catalog_path)
        for path in paths:
            if not path.exists():
                raise SemanticModelError(
                    f"缺少已审核配置文件：{path.name}"
                )
        before_stats = {
            path: (path.stat().st_size, path.stat().st_mtime_ns)
            for path in paths
        }
        raw_vocab = self._load_json(vocab_path, required=True)
        catalog_snapshot = None
        if self.account_catalog_path is not None:
            catalog_snapshot = self._load_json(
                self.account_catalog_path, required=True
            )
            validate_account_catalog(catalog_snapshot)
        if not isinstance(raw_vocab, list):
            raise SemanticModelError("词库快照必须是记录数组，已保留原配置")
        new_vocab = self._approved_records(raw_vocab, catalog_snapshot)
        if not new_vocab:
            raise SemanticModelError("词库为空或没有已审核记录，已保留原配置")
        new_categories = self._load_json(categories_path, required=True)
        if (
            not isinstance(new_categories, dict)
            or not isinstance(new_categories.get("categories"), dict)
            or not new_categories["categories"]
        ):
            raise SemanticModelError("语义分类文件为空或结构无效，已保留原配置")
        metadata = new_categories.get("metadata")
        if isinstance(metadata, dict):
            if metadata.get("vocab_sha256"):
                actual = semantic_records_digest(raw_vocab)
                if actual != str(metadata["vocab_sha256"]):
                    raise SemanticModelError(
                        "词库与语义分类不是同一版快照，已保留原配置"
                    )
            if metadata.get("catalog_sha256") and self.account_catalog_path:
                actual = hashlib.sha256(
                    self.account_catalog_path.read_bytes()
                ).hexdigest()
                if actual != str(metadata["catalog_sha256"]):
                    raise SemanticModelError(
                        "科目目录与词库快照不是同一版本，已保留原配置"
                    )
        previous = (
            previous_categories.get("categories")
            if isinstance(previous_categories, dict) else {}
        ) or {}
        categories = new_categories["categories"]
        approved_labels = {
            self._canonical_label(record.get("subject"))
            for record in new_vocab
            if str(record.get("subject") or "").strip()
        }
        sanitized_categories = {}
        raw_category_names = set(categories)
        for name, info in categories.items():
            if not isinstance(info, dict):
                continue
            all_subjects = [
                str(item).strip() for item in info.get("subjects", [])
                if str(item).strip()
            ]
            valid = [
                subject for subject in all_subjects
                if self._canonical_label(subject) in approved_labels
            ]
            invalid = [s for s in all_subjects if s not in valid]
            if invalid and info.get("manual_review"):
                raise SemanticModelError(
                    f"人工复核分类「{name}」引用了未审核科目："
                    + "、".join(invalid[:3])
                )
            copied = dict(info)
            copied["subjects"] = valid
            if all_subjects and not valid and _model_usable_category(name, copied):
                continue
            sanitized_categories[name] = copied
        categories = sanitized_categories
        new_categories["categories"] = categories
        # A usable category may never disappear or become an empty shell.
        # This applies to ordinary categories as well as manual-review ones.
        for name, old_info in previous.items():
            if not isinstance(old_info, dict):
                continue
            if _is_industry_template_category(name, old_info):
                continue
            if str(old_info.get("dimension") or "") in {
                "template", "industry", "industry_detail", "disambiguation",
            }:
                continue
            old_subjects = [
                str(item).strip() for item in old_info.get("subjects", [])
                if str(item).strip()
            ]
            if not old_subjects:
                continue
            new_info = categories.get(name)
            new_subjects = [
                str(item).strip() for item in (new_info or {}).get("subjects", [])
                if str(item).strip()
            ]
            if not isinstance(new_info, dict) or not new_subjects:
                raise SemanticModelError(
                    f"更新后的语义分类使既有分类失效：{name}，已保留原配置"
                )
        for name, info in categories.items():
            if not isinstance(info, dict) or not info.get("manual_review"):
                continue
            subjects = [
                str(item).strip() for item in info.get("subjects", [])
                if str(item).strip()
            ]
            valid_tags = [
                str(tag).strip() for tag in info.get("tags", [])
                if len(str(tag).strip()) >= 2
            ]
            if not valid_tags or not subjects:
                raise SemanticModelError(
                    f"人工复核分类缺少标签或科目：{name}，已保留原配置"
                )
            old_info = previous.get(name)
            if isinstance(old_info, dict) and old_info.get("manual_review"):
                old_subjects = {
                    self._canonical_label(item)
                    for item in old_info.get("subjects", [])
                    if str(item).strip()
                }
                new_subjects = {
                    self._canonical_label(item) for item in subjects
                }
                if not old_subjects <= new_subjects:
                    raise SemanticModelError(
                        f"人工复核分类「{name}」不能替换或移除已审核科目"
                    )
                def trigger_label(value):
                    return str(value or "").strip().casefold()

                old_tags = {
                    trigger_label(item) for item in old_info.get("tags", [])
                    if str(item).strip()
                }
                new_tags = {trigger_label(item) for item in valid_tags}
                if not old_tags <= new_tags:
                    raise SemanticModelError(
                        f"人工复核分类「{name}」不能移除关键标签"
                    )
                old_subject_count = len([
                    item for item in old_info.get("subjects", [])
                    if str(item).strip()
                ])
                if len(subjects) < old_subject_count:
                    raise SemanticModelError(
                        f"人工复核分类「{name}」科目数量不能热更新缩减"
                    )
            missing = [
                subject for subject in subjects
                if self._canonical_label(subject) not in approved_labels
            ]
            if missing:
                raise SemanticModelError(
                    f"人工复核分类「{name}」引用了未审核科目："
                    + "、".join(missing[:3])
                )
        for name, old_info in previous.items():
            if not isinstance(old_info, dict) or not old_info.get("manual_review"):
                continue
            new_info = categories.get(name)
            if (
                not isinstance(new_info, dict)
                or not new_info.get("manual_review")
                or (old_info.get("tags") and not new_info.get("tags"))
                or not [
                    item for item in new_info.get("subjects", [])
                    if str(item).strip()
                ]
            ):
                raise SemanticModelError(
                    f"更新后的语义分类缺少必要人工复核配置：{name}，已保留原配置"
                )
            if (
                isinstance(old_info, dict)
                and not old_info.get("manual_review")
                and old_info.get("subjects")
                and not new_info
            ):
                raise SemanticModelError(
                    f"更新后的语义分类不能使既有分类失效：{name}，已保留原配置"
                )
        after_stats = {
            path: (path.stat().st_size, path.stat().st_mtime_ns)
            for path in paths
        }
        if before_stats != after_stats:
            raise SemanticModelError(
                "读取词库快照期间文件版本发生变化，请重试"
            )
        new_preference = self._build_rule_preference(new_categories)
        new_ambiguous = self._build_ambiguous_rule_triggers(new_categories)
        return (
            new_vocab, new_categories, new_preference, new_ambiguous,
            catalog_snapshot,
        )

    def _approved_records(
        self, records: Any, catalog_snapshot: Optional[dict] = None,
    ) -> list:
        catalog = catalog_snapshot or self.account_catalog
        enriched = enrich_vocab_records(records, catalog)
        catalog_codes = {
            str(account.get("code") or "")
            for account in catalog.get("accounts", [])
        }
        formal_catalog = bool(catalog_codes)
        approved = []
        for row in enriched:
            if not is_approved_semantic_record(row):
                continue
            code = str(row.get("subject_code") or "").strip()
            if not formal_catalog or code not in catalog_codes:
                continue
            approved.append(row)
        return approved

    def _build_rule_preference(
        self, categories: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, str]:
        """L4 消歧规则：触发词 → 优先科目（规则 A 侧）。"""
        preference: Dict[str, str] = {}
        source = self.semantic_categories if categories is None else categories
        rules = source.get("disambiguation") or []
        if isinstance(rules, dict):
            rules = rules.get("rules", [])
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            key = f"{rule.get('a_code', '')}|{rule.get('a_detail') or ''}"
            for trigger in rule.get("triggers", []):
                token = str(trigger).strip().casefold()
                if token:
                    preference.setdefault(token, key)
        return preference

    def _build_ambiguous_rule_triggers(
        self, categories: Optional[Dict[str, Any]] = None,
    ) -> set[str]:
        source = self.semantic_categories if categories is None else categories
        rules = source.get("disambiguation") or []
        if isinstance(rules, dict):
            rules = rules.get("rules", [])
        triggers = set()
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            if str(rule.get("kind") or "") == "detail_pair":
                continue
            if str(rule.get("a_label") or "") == str(rule.get("b_label") or ""):
                continue
            for trigger in rule.get("triggers", []):
                token = str(trigger).strip().casefold()
                if token:
                    triggers.add(token)
        return triggers

    def _load_json(self, path: Path, *, required: bool = False) -> Any:
        """加载JSON文件"""
        if path.exists():
            with open(path, encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict) and "科目" in data:
                return data["科目"]
            return data
        if required:
            raise SemanticModelError(f"缺少已审核配置文件：{path.name}")
        return {}

    @staticmethod
    def _copy_record(record: Dict[str, Any]) -> Dict[str, Any]:
        copied = dict(record)
        for key in (
            "layer2", "layer3", "negative", "candidate_layer2",
            "candidate_layer3", "generated_terms_pending_spotcheck",
            "pending_terms",
        ):
            if isinstance(copied.get(key), list):
                copied[key] = list(copied[key])
        return copied

    def _find_vocab_record(self, subject_label: str) -> Optional[Dict[str, Any]]:
        """Resolve either a bare subject name or a validated 'code name' label."""
        label = str(subject_label).strip()
        direct = next(
            (record for record in self.vocab_library if record.get("subject") == label),
            None,
        )
        if direct:
            return self._copy_record(direct)

        code, separator, name = label.partition(" ")
        if not separator or not code.isdigit():
            return None
        normalized_name = re.sub(r"\s*[-—]\s*", "-", name.strip())
        parent_name, _dash, detail = normalized_name.partition("-")
        canonical_detail = self._canonical_label(detail)
        canonical_parent = self._canonical_label(parent_name)
        for record in self.vocab_library:
            if str(record.get("subject_code") or record.get("code", "")).strip() != code:
                continue
            record_label = str(record.get("subject") or "").strip()
            record_no_code = re.sub(r"^\d{4}\s*", "", record_label)
            record_parent = re.split(r"[-—]", record_no_code, maxsplit=1)[0]
            if self._canonical_label(record_parent) != canonical_parent:
                continue
            record_detail = str(record.get("subject_detail") or "").strip()
            if canonical_detail:
                if self._canonical_label(record_detail) == canonical_detail:
                    return self._copy_record(record)
            elif not record_detail:
                return self._copy_record(record)
        return None

    @staticmethod
    def _is_platform_brand_only(text: str) -> bool:
        """Reject a platform brand without an accounting business activity."""
        normalized = re.sub(
            r"[\s，。！？、,.!?:：;；（）()\[\]【】]+", "", str(text or "")
        ).casefold()
        if normalized.endswith("平台"):
            normalized = normalized[:-2]
        return normalized in PLATFORM_BRAND_ONLY_TERMS

    def _matched_platform_review_categories(self, text: str) -> list[str]:
        """Return every explicit high-risk category before normal rules."""
        text_lower = str(text or "").casefold()
        has_platform_context = any(
            term.casefold() in text_lower for term in PLATFORM_CONTEXT_TERMS
        )
        matched = []
        for category, info in self.semantic_categories.get("categories", {}).items():
            if not info.get("manual_review"):
                continue
            is_platform_review = bool(info.get("platform_scope")) or str(category).startswith("平台")
            if is_platform_review and not has_platform_context:
                continue
            if any(
                len(str(tag).strip()) >= 2
                and str(tag).strip().casefold() in text_lower
                for tag in info.get("tags", [])
                if str(tag).strip()
            ):
                matched.append(str(category))
        return matched

    def _matched_platform_review_category(self, text: str) -> Optional[str]:
        """Compatibility wrapper: first forced-review category, if any."""
        matched = self._matched_platform_review_categories(text)
        return matched[0] if matched else None

    @_serialized_matcher_call
    def match_exact(self, text: str) -> list:
        """精确匹配（四层词库 v2）：L1/L2/L3 各自评分，取最优。

        v1 是「L1 命中就不再往下看」，遇到短的 L1 词会盖住更长的 L2/L3 词
        （例："收取押金" 被 L1 "押金" 抢走，其实 L2 "收取押金" 更准）。
        v2 三层都算分，按 (分数, 层级, 命中词长, 覆盖率) 取最优。
        """
        results = []
        text_lower = str(text or "").lower().strip()
        text_stripped = str(text or "").strip()
        for record in self.vocab_library:
            best = self._best_layer_hit(record, text_lower, text_stripped)
            if best is None:
                continue
            score, match_type, matched_word = best
            enriched_record = self._copy_record(record)
            enriched_record.update({
                "match_type": match_type,
                "matched_word": matched_word,
                "score": score,
                "posting_eligible": False,
                "eligibility_basis": "纯检索结果尚未通过入账资格校验",
            })
            results.append({"record": enriched_record,
                            "match_type": match_type,
                            "matched_word": matched_word,
                            "score": score,
                            "posting_eligible": False,
                            "eligibility_basis": "纯检索结果尚未通过入账资格校验"})

        results = self._disambiguate(results, text_lower)
        results = self._prune_shadowed_matches(results, text_lower)
        preferred = self._preferred_rule_keys(text_lower)
        results.sort(key=lambda x: (x["score"],
                                    _LAYER_RANK.get(x["match_type"], 0),
                                    len(x["matched_word"]),
                                    len(x["matched_word"]) / max(len(text_lower), 1),
                                    1 if self._record_rule_key(x["record"])
                                    in preferred else 0),
                     reverse=True)
        return results

    def _record_hits(self, record: Dict[str, Any], text_lower: str) -> list[tuple]:
        """Return every phrase occurrence owned by one vocabulary record."""
        hits: list[tuple] = []

        def add(word: str, layer: str) -> None:
            needle = str(word or "").strip().casefold()
            if not needle:
                return
            start = 0
            while True:
                found = text_lower.find(needle, start)
                if found < 0:
                    break
                hits.append((found, found + len(needle), needle, layer))
                start = found + max(1, len(needle))

        add(str(record.get("input") or ""), "exact")
        for word in layer_words(record.get("layer2")):
            add(word, "layer2")
        for word in layer_words(record.get("layer3")):
            if len(str(word).strip()) >= 2:
                add(word, "layer3")
        return hits

    def _prune_shadowed_matches(self, results: list, text_lower: str) -> list:
        """Drop a record only when every one of its hits is covered elsewhere."""
        if len(results) < 2:
            return results

        def occurrences(haystack: str, needle: str) -> list[tuple[int, int]]:
            spans = []
            start = 0
            while needle:
                found = haystack.find(needle, start)
                if found < 0:
                    break
                spans.append((found, found + len(needle)))
                start = found + max(1, len(needle))
            return spans

        all_hits: dict[str, list[tuple]] = {}
        for item in results:
            key = SemanticMatcher._record_rule_key(item.get("record", {}))
            bucket = all_hits.setdefault(key, [])
            for hit in self._record_hits(item.get("record", {}), text_lower):
                if hit not in bucket:
                    bucket.append(hit)
        kept = []
        for item in results:
            key = SemanticMatcher._record_rule_key(item.get("record", {}))
            own_hits = all_hits.get(key, [])
            if not own_hits:
                kept.append(item)
                continue
            other_long_words = [
                (other_key, other_start, other_end, other_word)
                for other_key, hits in all_hits.items()
                if other_key != key
                for other_start, other_end, other_word, _layer in hits
            ]
            shadowed = all(
                any(
                    len(other_word) > len(own_word)
                    and other_start <= own_start
                    and own_end <= other_end
                    and own_word in other_word
                    for _other_key, other_start, other_end, other_word
                    in other_long_words
                )
                for own_start, own_end, own_word, _layer in own_hits
            )
            if not shadowed:
                kept.append(item)
        return kept

    @staticmethod
    def _record_rule_key(record: Dict[str, Any]) -> str:
        return (f"{record.get('subject_code', '')}|"
                f"{record.get('subject_detail') or ''}")

    def _preferred_rule_keys(self, text_lower: str) -> set:
        """文本里命中的消歧触发词 → 规则 A 侧的科目键（同分时优先）。"""
        return {key for token, key in self._rule_preference.items()
                if token and token in text_lower}

    @staticmethod
    def _best_layer_hit(record: Dict[str, Any], text_lower: str,
                        text_stripped: str):
        """返回 (score, match_type, matched_word) 或 None —— 三层里最优的一层。"""
        best = None

        # 命中词长度优先，层级只用于同长度决胜。整句命中再单独加权。
        # 这样 L2“固定资产折旧”(6字) 一定压过 L1“固定资产”(4字)，
        # 不会出现短 L1 底分反压更具体长词的倒挂。
        length_weight = 100
        layer_bonus = {"exact": 30, "layer2": 20, "layer3": 10}
        full_bonus = 10000

        def consider(score: int, match_type: str, word: str):
            nonlocal best
            if word == text_stripped:
                score += full_bonus
            if best is None or score > best[0]:
                best = (score, match_type, word)

        # Layer1：精确词
        input_word = str(record.get("input") or "").strip()
        if input_word and input_word.lower() in text_lower:
            consider(len(input_word) * length_weight + layer_bonus["exact"],
                     "exact", input_word)

        # Layer2：书面同义词（长词优先）
        for word in sorted(layer_words(record.get("layer2")), key=len, reverse=True):
            if word.lower() in text_lower:
                consider(len(word) * length_weight + layer_bonus["layer2"],
                         "layer2", word)
                break

        # Layer3：口语/场景短语（同样按长度优先）
        for word in layer_words(record.get("layer3")):
            if len(word) >= 2 and word.lower() in text_lower:
                consider(len(word) * length_weight + layer_bonus["layer3"],
                         "layer3", word)

        return best

    def _disambiguate(self, results: list, text_lower: str) -> list:
        """L4 消歧：负面词命中且不是本条命中词 → 丢弃该候选。

        例："学习费用" 命中差旅费的负面词"学习费"时，差旅费让位给培训费。
        """
        if not results:
            return results
        if self._has_multi_business_signal(text_lower):
            # With independent amount-bearing transactions in one sentence,
            # removing one candidate because another account is mentioned
            # would erase real evidence and bind the wrong amount to the
            # surviving candidate.  Leave both rows for mandatory review.
            return results
        kept = []
        for item in results:
            negatives = layer_words(item["record"].get("negative"))
            hit = item.get("matched_word", "")
            record_hits = self._record_hits(item.get("record", {}), text_lower)
            negative_hits = []
            for word in negatives:
                needle = word.casefold()
                if not needle or needle == str(hit).casefold():
                    continue
                start = 0
                while True:
                    found = text_lower.find(needle, start)
                    if found < 0:
                        break
                    negative_hits.append((found, found + len(needle)))
                    start = found + max(1, len(needle))
            if negative_hits and record_hits:
                # A negative phrase only removes evidence it actually covers.
                # An independent occurrence in another clause (for example
                # “购买设备...同时计提固定资产折旧”) remains separate business
                # evidence and must not be deleted by the whole-sentence scan.
                def same_business_unit(
                    own_start: int, own_end: int,
                    neg_start: int, neg_end: int,
                ) -> bool:
                    if neg_start <= own_start and own_end <= neg_end:
                        return True
                    left = min(own_start, neg_start)
                    right = max(own_end, neg_end)
                    between = text_lower[left:right]
                    return not re.search(
                        r"[。；;，,\n]|同时|并且|另外|以及|顺便|还要",
                        between,
                    )

                every_hit_excluded = all(
                    any(
                        same_business_unit(
                            own_start, own_end, neg_start, neg_end
                        )
                        for neg_start, neg_end in negative_hits
                    )
                    for own_start, own_end, _word, _layer in record_hits
                )
                if every_hit_excluded:
                    continue
            kept.append(item)
        return kept

    @_serialized_matcher_call
    def match_semantic_bridge(self, text: str) -> list:
        """语义桥接匹配（纯查表）"""
        # 从AccountingDemo移植的语义桥接逻辑
        results = []
        text_lower = text.lower().strip()
        forced_review_categories = self._matched_platform_review_categories(text)
        tag_index = self.semantic_categories.get("tag_index") or {}
        if not tag_index and not forced_review_categories:
            return results

        subject_scores = {}

        for tag, entries in tag_index.items():
            if len(tag) < 2:
                continue
            if tag in text_lower:
                for entry in entries:
                    if _is_industry_template_category(entry.get("category", "")):
                        continue
                    cat = entry['category']
                    for subj in entry['subjects']:
                        if subj not in subject_scores:
                            subject_scores[subj] = {
                                'categories': set(),
                                'tags': [],
                                'score': 0
                            }
                        subject_scores[subj]['categories'].add(cat)
                        subject_scores[subj]['tags'].append(tag)
                        subject_scores[subj]['score'] += len(tag) * 10

        for subj, info in subject_scores.items():
            record = self._find_vocab_record(subj)
            if record:
                categories = self.semantic_categories.get("categories", {})
                review_infos = [
                    categories.get(category, {})
                    for category in info["categories"]
                    if isinstance(categories.get(category), dict)
                ]
                manual_review = any(
                    entry.get("manual_review") for entry in review_infos
                )
                review_messages = [
                    str(entry.get("review_message") or "").strip()
                    for entry in review_infos
                    if entry.get("manual_review")
                ]
                review_message = next(
                    (message for message in review_messages if message),
                    "该业务涉及多个科目，请核对原始结算单后拆分录入",
                ) if manual_review else ""
                results.append({
                    "record": {**record, "manual_review_required": manual_review,
                               "review_message": review_message},
                    "match_type": "semantic_bridge",
                    "matched_word": "、".join(info['tags'][:5]),
                    "score": info['score'],
                    "categories": list(info['categories']),
                    "manual_review_required": manual_review,
                    "review_message": review_message,
                    "rule_category": "、".join(sorted(info["categories"])),
                    "rule_basis": "词库语义标签匹配："
                    + "、".join(info["tags"][:5]),
                    "posting_eligible": False,
                    "eligibility_basis": "普通语义桥接只提供建议，需经歧义与复核门禁",
                })

        # Bridge is an independent entry point. It must perform the same
        # forced-review decision as match_with_ai without relying on the
        # optional tag_index being in sync with categories.
        categories = self.semantic_categories.get("categories", {})
        seen_forced = {
            (
                str(row.get("rule_category") or ""),
                str((row.get("record") or {}).get("subject") or ""),
            )
            for row in results
        }
        for category in forced_review_categories:
            category_info = categories.get(category)
            if not isinstance(category_info, dict):
                raise SemanticModelError(f"强制复核分类缺少配置对象：{category}")
            subjects = [
                str(item).strip()
                for item in category_info.get("subjects", [])
                if isinstance(item, str) and item.strip()
            ]
            if not category_info.get("manual_review") or not subjects:
                raise SemanticModelError(
                    f"强制复核分类缺少有效科目配置：{category}"
                )
            message = str(
                category_info.get("review_message")
                or "该业务涉及多个科目，请核对原始结算单后拆分录入"
            ).strip()
            for subject in subjects:
                record = self._find_vocab_record(subject)
                if not record:
                    raise SemanticModelError(
                        f"强制复核科目未完整配置：{subject}"
                    )
                key = (category, str(record.get("subject") or ""))
                if key in seen_forced:
                    continue
                seen_forced.add(key)
                enriched = {
                    **record,
                    "manual_review_required": True,
                    "review_message": message,
                    "rule_category": category,
                    "rule_basis": "摘要命中平台多科目强制拆分规则",
                    "recommendation_reason": "结算项目必须逐项拆分",
                    "posting_eligible": False,
                }
                results.append({
                    "record": enriched,
                    "match_type": "semantic_bridge",
                    "matched_word": "、".join(
                        str(tag) for tag in category_info.get("tags", [])[:5]
                    ),
                    "score": 200,
                    "categories": [category],
                    "manual_review_required": True,
                    "review_message": message,
                    "rule_category": category,
                    "rule_basis": "摘要命中平台多科目强制拆分规则",
                    "recommendation_reason": "结算项目必须逐项拆分",
                    "posting_eligible": False,
                })

        if self._has_multi_business_signal(text):
            if not results:
                return self._multi_business_review_matches(
                    text, all_matches=[]
                )
            message = (
                "摘要包含两笔及以上带独立金额的业务，请拆分成多张凭证，"
                "系统不会用单张凭证合并这两笔业务"
            )
            for row in results:
                row["manual_review_required"] = True
                row["review_message"] = message
                row["posting_eligible"] = False
                record = dict(row.get("record") or {})
                record["manual_review_required"] = True
                record["review_message"] = message
                record["posting_eligible"] = False
                row["record"] = record

        manual_messages = []
        for tag, entries in tag_index.items():
            if len(tag) < 2 or tag not in text_lower:
                continue
            for entry in entries:
                category_info = self.semantic_categories.get(
                    "categories", {}
                ).get(entry.get("category", ""), {})
                if isinstance(category_info, dict) and category_info.get(
                    "manual_review"
                ):
                    message = str(
                        category_info.get("review_message") or ""
                    ).strip()
                    if message:
                        manual_messages.append(message)
        if manual_messages:
            message = manual_messages[0]
            if not results:
                results.append({
                    "record": {
                        "manual_review_required": True,
                        "review_message": message,
                    },
                    "match_type": "semantic_bridge",
                    "matched_word": "",
                    "score": 100,
                    "categories": [],
                    "manual_review_required": True,
                    "review_message": message,
                    "rule_category": "人工复核",
                    "rule_basis": "语义标签命中需人工拆分确认",
                })
            for row in results:
                row["manual_review_required"] = True
                row["review_message"] = message
                row["record"] = {
                    **dict(row.get("record") or {}),
                    "manual_review_required": True,
                    "review_message": message,
                }
        results.sort(key=lambda x: x['score'], reverse=True)
        if any(row.get("manual_review_required") for row in results):
            message = next(
                (
                    str(row.get("review_message") or "")
                    for row in results if row.get("review_message")
                ),
                "该业务涉及多个科目，请核对原始结算单后拆分录入",
            )
            for row in results:
                row["manual_review_required"] = True
                row["review_message"] = message
                row["record"] = {
                    **dict(row.get("record") or {}),
                    "manual_review_required": True,
                    "review_message": message,
                    "posting_eligible": False,
                }
            for row in results:
                row["posting_eligible"] = False
        else:
            for row in results:
                row.setdefault("posting_eligible", True)
        limit = (
            None
            if forced_review_categories or self._has_multi_business_signal(text)
            else 3
        )
        return results if limit is None else results[:limit]

    @_serialized_matcher_call
    def match_rules(self, text: str) -> list:
        """Return only high-confidence explicit and synonym vocabulary rules."""
        if self._is_platform_brand_only(text) or self._matched_platform_review_category(text):
            return []
        all_matches = self.match_exact(text)
        if not all_matches:
            return []
        if self._multi_business_review_matches(
            text, all_matches=all_matches
        ):
            return []
        # A more specific colloquial candidate must be allowed to win before
        # any shorter L1/L2 term is auto-posted.
        if all_matches[0].get("match_type") not in {"exact", "layer2"}:
            return []
        if self._has_ambiguous_autopick(all_matches, text):
            return []
        eligible = [
            result
            for result in all_matches
            if result.get("match_type") in {"exact", "layer2"}
        ]
        for index, result in enumerate(eligible):
            is_top = index == 0
            result["posting_eligible"] = is_top
            result["eligibility_basis"] = (
                "首位候选通过高置信规则、歧义与多业务门禁"
                if is_top else
                "备选候选未通过首位唯一性校验，仅供人工选择"
            )
            record = result.get("record")
            if isinstance(record, dict):
                record["posting_eligible"] = is_top
                record["eligibility_basis"] = result["eligibility_basis"]
        return eligible

    def _has_ambiguous_autopick(self, matches: list, text: str) -> bool:
        """Refuse an auto-pick when its selected phrase also routes elsewhere."""
        if not matches:
            return False
        top = matches[0]
        top_word = str(top.get("matched_word") or "").strip().casefold()
        top_key = SemanticMatcher._record_rule_key(top.get("record", {}))
        if not top_word:
            return False
        if top_word in self._ambiguous_rule_triggers:
            return True
        text_lower = str(text or "").casefold()
        top_hits = self._record_hits(top.get("record", {}), text_lower)

        # Check ownership across every layer and the complete vocabulary.
        # A colloquial L3 owned by another account is still evidence that an
        # L1 shortcut cannot be auto-posted safely.
        for record in self.vocab_library:
            if SemanticMatcher._record_rule_key(record) == top_key:
                continue
            authoritative = {
                str(record.get("input") or "").strip().casefold(),
                *(word.strip().casefold() for word in layer_words(record.get("layer2"))),
                *(word.strip().casefold() for word in layer_words(record.get("layer3"))),
            }
            if top_word in authoritative:
                return True

        # Independent hit positions owned by a different account are separate
        # business evidence even when they are not the top record's best word.
        for other in matches[1:]:
            other_key = SemanticMatcher._record_rule_key(other.get("record", {}))
            if other_key == top_key:
                continue
            if str(other.get("matched_word") or "").strip().casefold() == top_word:
                return True
            other_hits = self._record_hits(other.get("record", {}), text_lower)
            if any(
                top_end <= other_start or other_end <= top_start
                for top_start, top_end, _tw, _tl in top_hits
                for other_start, other_end, _ow, _ol in other_hits
            ):
                return True

        def spans(needle: str) -> list[tuple[int, int]]:
            out = []
            start = 0
            while needle:
                found = text_lower.find(needle, start)
                if found < 0:
                    break
                out.append((found, found + len(needle)))
                start = found + max(1, len(needle))
            return out

        for other in matches[1:]:
            other_key = SemanticMatcher._record_rule_key(other.get("record", {}))
            other_word = str(other.get("matched_word") or "").strip().casefold()
            if other_key == top_key or not other_word:
                continue
            if any(
                top_end <= other_start or other_end <= top_start
                for top_start, top_end in spans(top_word)
                for other_start, other_end in spans(other_word)
            ):
                return True
        return False

    def _multi_business_review_matches(
        self, text: str, *, all_matches: Optional[list] = None,
    ) -> list:
        """Detect genuinely independent amount-bearing transactions.

        This guard deliberately requires both coordination wording and at
        least two amount expressions. A single business sentence can contain
        several accounting concepts, but that must not be mistaken for a
        multi-transaction split.
        """
        value = str(text or "")
        if not self._has_multi_business_signal(value):
            return []
        if all_matches is None:
            all_matches = self.match_exact(value)
        message = (
            "摘要包含两笔及以上带独立金额的业务，请拆分成多张凭证，"
            "系统不会用单张凭证合并这两笔业务"
        )
        if not all_matches:
            message = (
                "摘要包含两笔及以上带独立金额的业务，请拆分成多张凭证，"
                "系统不会用单张凭证合并这两笔业务"
            )
            record = {
                "manual_review_required": True,
                "review_message": message,
                "match_type": "multi_business_review",
                "rule_category": "多笔业务拆分",
                "rule_basis": "检测到多个独立金额和分句业务信号",
                "recommendation_reason": "多笔业务必须分别核对金额并入账",
            }
            return [{
                "record": record,
                "match_type": "multi_business_review",
                "matched_word": "",
                "score": 100,
                "category": "多笔业务拆分",
                "rule_category": "多笔业务拆分",
                "rule_basis": record["rule_basis"],
                "recommendation_reason": record["recommendation_reason"],
                "reason": record["recommendation_reason"],
                "manual_review_required": True,
                "review_message": message,
            }]
        results = []
        seen_keys = set()
        for row in all_matches:
            key = self._record_rule_key(row.get("record", {}))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            record = dict(row.get("record", {}))
            matched_word = str(row.get("matched_word") or "").strip()
            record.update({
                "match_type": "multi_business_review",
                "rule_category": "多笔业务拆分",
                "rule_basis": f"检测到独立业务词：{matched_word}",
                "recommendation_reason": "多笔业务必须分别核对金额并入账",
                "manual_review_required": True,
                "review_message": message,
                "posting_eligible": False,
                "eligibility_basis": "多笔业务必须区分后逐笔入账",
            })
            results.append({
                "record": record,
                "match_type": "multi_business_review",
                "matched_word": matched_word,
                "score": 100,
                "category": "多笔业务拆分",
                "rule_category": "多笔业务拆分",
                "rule_basis": record["rule_basis"],
                "recommendation_reason": record["recommendation_reason"],
                "reason": record["recommendation_reason"],
                "manual_review_required": True,
                "review_message": message,
                "posting_eligible": False,
            })
        return results or self._multi_business_review_matches(
            value, all_matches=[]
        )

    @staticmethod
    def _has_multi_business_signal(text: str) -> bool:
        value = str(text or "")
        amounts = list(re.finditer(
            r"(?:人民币|CNY|￥|¥)?\s*[+\-－]?\s*"
            r"(?:\d[\d,]*(?:\.\d+)?|[零一二两三四五六七八九十百千万]+)\s*"
            r"(?:万元|千元|元|块钱|块|万)",
            value,
        ))
        if len(amounts) < 2:
            return False
        segments = [
            segment.strip()
            for segment in re.split(r"[。；;\n]", value)
            if segment.strip()
        ]
        segments_with_amount = [
            segment for segment in segments
            if re.search(
                r"(?:人民币|CNY|￥|¥)?\s*[+\-－−﹣负]?\s*"
                r"(?:\d[\d,]*(?:\.\d+)?|[零一二两三四五六七八九十百千万]+)\s*"
                r"(?:万元|千元|元|块钱|块|万)",
                segment,
            )
        ]
        if len(segments_with_amount) >= 2:
            return True
        labels = [
            str(match.group(1) or "")
            for match in re.finditer(
                r"(价税合计|含税总额|含税金额|不含税总额|不含税金额|"
                r"未税金额|未税价|税额|金额)",
                value,
            )
        ]
        if labels:
            try:
                from natural_entry import _extract_amount_components
                _extract_amount_components(value)
                return False
            except ValueError:
                # Conflicting or partially understood price/tax components
                # must be reviewed rather than compressed into one amount.
                return True
        return True

    @staticmethod
    def _layer3_terms(record: Dict[str, Any]) -> list:
        """Return editable colloquial terms, excluding conflict metadata."""
        return layer_words(record.get("layer3"))

    def _category_layer3_hints(self, info: Dict[str, Any], text: str,
                               limit: int = 2) -> list:
        """Attach only Layer 3 phrases actually present in the current input."""
        terms = []
        seen = set()
        for subject in info.get("subjects", []):
            record = self._find_vocab_record(subject)
            if not record:
                continue
            for term in self._layer3_terms(record):
                key = term.casefold()
                if key not in seen:
                    terms.append(term)
                    seen.add(key)

        text_lower = text.casefold()
        relevant = [term for term in terms if term.casefold() in text_lower]
        return relevant[:limit]

    @staticmethod
    def _canonical_label(value: Any) -> str:
        return re.sub(r"[\s【】\[\]（）()·/／—－-]+", "", str(value or "")).casefold()

    def _known_detail_aliases(self, code: str) -> set[str]:
        aliases = set()
        for record in self.vocab_library:
            if str(record.get("subject_code") or "").strip() != str(code):
                continue
            for value in (record.get("subject_detail"),):
                canonical = self._canonical_label(value)
                if len(canonical) >= 2:
                    aliases.add(canonical)
        for template in (self.account_catalog.get("templates") or {}).values():
            for value in (template.get("recommended_details") or {}).get(str(code), []):
                canonical = self._canonical_label(value)
                if len(canonical) >= 2:
                    aliases.add(canonical)
        for value in DETAIL_ALIASES.get(str(code), set()):
            aliases.add(self._canonical_label(value))
        return aliases

    def _prefer_specific_subject(
        self, resolved: Optional[str], allowed: list[str],
    ) -> Optional[str]:
        # Preserve the subject the model actually selected.  Silently
        # replacing a valid parent account with a unique child changes the
        # accounting detail without any rule or user confirmation.
        return resolved

    def _resolve_ai_subject(self, raw: str, allowed: list[str]) -> Optional[str]:
        """Resolve compact/detail names without guessing a sibling detail."""
        candidate = str(raw or "").strip()
        if not candidate:
            return None
        if candidate in allowed:
            return candidate
        folded = self._canonical_label(candidate)
        candidate_code, candidate_base, candidate_detail = self._subject_parts(candidate)
        canonical_candidate_base = self._canonical_label(candidate_base)
        canonical_candidate_detail = self._canonical_label(candidate_detail)
        matches = []
        for subject in allowed:
            label = str(subject).strip()
            allowed_code, allowed_base, allowed_detail = self._subject_parts(label)
            canonical_allowed_base = self._canonical_label(allowed_base)
            canonical_allowed_detail = self._canonical_label(allowed_detail)
            matched = False
            if not candidate_code and not candidate_detail:
                if canonical_allowed_detail:
                    matched = bool(
                        len(folded) >= 2 and folded == canonical_allowed_detail
                    )
                else:
                    matched = folded == canonical_allowed_base
            elif candidate_code and not candidate_detail:
                matched = bool(
                    candidate_code == allowed_code
                    and canonical_candidate_base == canonical_allowed_base
                    and not canonical_allowed_detail
                )
            else:
                if candidate_code and candidate_code != allowed_code:
                    continue
                if canonical_candidate_base != canonical_allowed_base:
                    continue
                if canonical_allowed_detail:
                    matched = canonical_candidate_detail == canonical_allowed_detail
                else:
                    # A hidden real subject must never be silently downgraded
                    # to its displayed parent. Only an exact subject actually
                    # shown in the prompt is accepted.
                    matched = False
            if matched:
                matches.append(label)
        if len(matches) > 1 and candidate_detail:
            exact_details = [
                label for label in matches
                if self._canonical_label(self._subject_parts(label)[2])
                == canonical_candidate_detail
            ]
            if len(exact_details) == 1:
                return exact_details[0]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _subject_parts(label: str) -> tuple[str, str, str]:
        text_label = str(label or "").strip()
        match = re.match(r"^\s*(\d{4})\s+(.+?)\s*$", text_label)
        code = match.group(1) if match else ""
        rest = match.group(2) if match else text_label
        rest = re.sub(r"\s*[-—－]\s*", "-", rest)
        base, _sep, detail = rest.partition("-")
        return code, base.strip(), detail.strip()

    def _resolve_ai_category(
        self, raw_category: str, raw_subject: str, categories: dict,
        text: str = "",
    ) -> tuple[str, Optional[dict], Optional[str]]:
        result = self._resolve_ai_category_inner(
            raw_category, raw_subject, categories, text=text
        )
        raw = str(raw_category or "").strip()
        raw = re.sub(r"^科目\s*[-—:：]\s*", "", raw).strip()
        match = re.match(r"^(\d{4})\b\s*", raw)
        if not match:
            return result
        expected_code = match.group(1)
        name, info, subject = result
        if subject and self._subject_parts(subject)[0] != expected_code:
            return raw_category, None, None
        if not subject and info:
            codes = {
                self._subject_parts(str(item))[0]
                for item in info.get("subjects", [])
                if str(item).strip()
            }
            if codes and expected_code not in codes:
                return raw_category, None, None
        return result

    def _resolve_ai_category_inner(
        self, raw_category: str, raw_subject: str, categories: dict,
        text: str = "",
    ) -> tuple[str, Optional[dict], Optional[str]]:
        raw = str(raw_category or "").strip()
        raw = re.sub(r"^科目\s*[-—:：]\s*", "", raw).strip()
        raw_code_match = re.match(r"^(\d{4})\b\s*", raw)
        raw_code = raw_code_match.group(1) if raw_code_match else ""
        raw_without_code = raw[raw_code_match.end():] if raw_code_match else raw
        raw_compare = self._canonical_label(raw_without_code)
        if not raw_compare or _is_industry_template_category(raw):
            return raw, None, None
        usable = {
            name: info for name, info in categories.items()
            if _model_usable_category(name, info)
        }

        def resolve_swapped_subject(subject_text: str, allowed: list[str]) -> Optional[str]:
            # Category and subject are distinct semantic fields. A model
            # output that swaps them must be reviewed instead of guessed.
            return None

        canonical_raw = raw_compare

        # Recover a fully reversed pair by scoring full label, detail and base
        # matches. Ambiguous parent matches are rejected instead of taking the
        # first configured sibling.
        reversed_candidates = []
        for alt_name, alt_info in usable.items():
            if self._canonical_label(alt_name) != self._canonical_label(raw_subject):
                continue
            for subject in alt_info.get("subjects", []):
                subject_str = str(subject).strip()
                if not subject_str:
                    continue
                subject_code_value, base, detail = self._subject_parts(subject_str)
                if raw_code and subject_code_value != raw_code:
                    continue
                canonical_full = self._canonical_label(f"{base}{detail}")
                canonical_base = self._canonical_label(base)
                canonical_detail = self._canonical_label(detail)
                score = 0
                if canonical_full and canonical_full == canonical_raw:
                    score = 3
                elif canonical_detail and canonical_detail == canonical_raw:
                    score = 2
                if score:
                    reversed_candidates.append(
                        (score, subject_str, alt_name, alt_info)
                    )
        if False and reversed_candidates:
            reversed_candidates.sort(key=lambda row: row[0], reverse=True)
            top_score = reversed_candidates[0][0]
            top_rows = [row for row in reversed_candidates if row[0] == top_score]
            if len({row[1] for row in top_rows}) == 1:
                _score, subject_str, alt_name, alt_info = top_rows[0]
                return alt_name, alt_info, subject_str

        if raw in categories and raw not in usable:
            return raw, None, None
        if raw in usable:
            allowed = [
                str(x).strip() for x in categories[raw].get("subjects", [])
                if str(x).strip()
            ]
            resolved = self._resolve_ai_subject(raw_subject, allowed)
            if not resolved:
                resolved = resolve_swapped_subject(raw_subject, allowed)
            resolved = self._prefer_specific_subject(resolved, allowed)
            return raw, categories[raw], resolved

        def text_tag_score(info: dict) -> int:
            text_lower = str(text or "").casefold()
            return sum(
                len(tag)
                for tag in info.get("tags", [])
                if str(tag).strip()
                and str(tag).casefold() in text_lower
            )

        for name, info in usable.items():
            if self._canonical_label(name) == canonical_raw:
                allowed = [
                    str(x).strip() for x in info.get("subjects", [])
                    if str(x).strip()
                ]
                resolved = self._resolve_ai_subject(raw_subject, allowed)
                if not resolved:
                    resolved = resolve_swapped_subject(raw_subject, allowed)
                resolved = self._prefer_specific_subject(resolved, allowed)
                return name, info, resolved

        # Match a category alias only when the returned category has declared
        # subject or tag evidence. Unknown categories cannot be inferred merely
        # from a common subject such as 主营业务收入.
        raw_category_matches = []
        for name, info in usable.items():
            allowed = [str(x).strip() for x in info.get("subjects", []) if str(x).strip()]
            resolved = self._resolve_ai_subject(raw_subject, allowed)
            category_matched_subjects = []
            if canonical_raw:
                for subject in allowed:
                    _code, base, detail = self._subject_parts(subject)
                    if canonical_raw in {
                        self._canonical_label(base),
                        self._canonical_label(detail),
                        self._canonical_label(f"{base}{detail}"),
                    }:
                        category_matched_subjects.append(subject)
            # Category identity must come from an actual displayed category
            # name or tag. A subject full-name placed in the category field
            # is a field swap, not an alias for that category.
            alias_names = [
                self._canonical_label(tag)
                for tag in [name] + list(info.get("tags", []))
                if len(self._canonical_label(tag)) >= 2
                and self._canonical_label(tag) not in {
                    self._canonical_label(subject)
                    for subject in allowed
                }
            ]
            # Category names and tags must match exactly after normalisation.
            # The only permitted generated variants are the standard fee
            # suffixes ("差旅" -> "差旅费"/"差旅费用"). Negations, explanatory
            # prefixes or arbitrary two-character extensions are never
            # accepted as an approved category alias.
            allowed_suffixes = ("费用", "费")
            alias_tag_hit = any(
                alias == canonical_raw
                or (
                    any(canonical_raw == alias + suffix
                        for suffix in allowed_suffixes)
                )
                for alias in alias_names
                if alias
            )
            if not resolved or not alias_tag_hit:
                continue
            score = text_tag_score(info) * 10
            score += 25 if resolved else 0
            score += 15 if alias_tag_hit else 0
            if str(info.get("dimension") or "") == "disambiguation":
                score -= 80
            if info.get("manual_review") and not text_tag_score(info):
                score -= 60
            if name in str(raw):
                score += 30
            if canonical_raw and canonical_raw in self._canonical_label(name):
                score += 10
            raw_category_matches.append((score, name, info, resolved))
        if raw_category_matches:
            raw_category_matches.sort(
                key=lambda row: (
                    row[0],
                    0 if row[2].get("manual_review") else 1,
                    0 if str(row[2].get("dimension") or "") == "disambiguation" else 1,
                    len(row[1]),
                ),
                reverse=True,
            )
            top_score = raw_category_matches[0][0]
            top_rows = [row for row in raw_category_matches if row[0] == top_score]
            if len({(row[1], row[3]) for row in top_rows}) == 1:
                row = top_rows[0]
                return row[1], row[2], row[3]
            return raw, None, None
        return raw, None, None

    @_serialized_matcher_call
    def match_with_ai(self, text: str, max_results: int = 5) -> list:
        """
        使用AI模型进行语义匹配
        当词库无法匹配时，使用本地Qwen模型理解语义
        """
        if self._is_platform_brand_only(text):
            return []
        if (
            isinstance(max_results, bool)
            or not isinstance(max_results, int)
            or max_results <= 0
        ):
            raise SemanticModelError("max_results 必须是正整数")

        forced_review_categories = self._matched_platform_review_categories(text)
        if not forced_review_categories:
            multi_business = self._multi_business_review_matches(text)
            if multi_business:
                return multi_business

        # 构建分类清单
        categories = self.semantic_categories.get("categories", {})
        for category in forced_review_categories:
            if str(category) != str(category).strip():
                raise SemanticModelError(
                    f"强制复核分类名称含首尾空白：{category!r}"
                )
            forced_info = categories.get(category)
            if not isinstance(forced_info, dict):
                raise SemanticModelError(
                    f"强制复核分类缺少配置对象：{category}"
                )
            if forced_info.get("industry_template"):
                raise SemanticModelError(
                    f"强制复核分类不得标记为行业模板：{category}"
                )
            raw_subjects = forced_info.get("subjects")
            if not isinstance(raw_subjects, list):
                raise SemanticModelError(
                    f"强制复核科目容器无效：{category}"
                )
            forced_subjects = [
                str(item).strip() for item in raw_subjects
                if isinstance(item, str) and item.strip()
            ]
            if not forced_info.get("manual_review") or not forced_subjects:
                raise SemanticModelError(
                    f"强制复核分类缺少有效科目配置：{category}"
                )
        usable_categories = [
            (name, info) for name, info in categories.items()
            if _model_usable_category(name, info)
        ]
        cat_list = []
        cat_relevance = []
        category_layer3_hints = {}
        category_subjects = {}
        usable_map = dict(usable_categories)
        for i, (cat_name, info) in enumerate(usable_categories):
            # Keep compact representatives and rank input-matching categories
            # first, then enforce an explicit prompt budget below.
            raw_tags = _prompt_tags_for(info)
            def tag_matches(tag: str) -> bool:
                normalized = tag.casefold()
                if not normalized:
                    return False
                if normalized in text.casefold():
                    return True
                return (
                    len(normalized) >= 4
                    and any(
                        normalized[index:index + 2] in text.casefold()
                        for index in range(len(normalized) - 1)
                    )
                )
            matched_tags = [
                tag for tag in raw_tags
                if len(tag) >= 2 and tag_matches(tag)
            ]
            remaining_tags = [tag for tag in raw_tags if tag not in matched_tags]
            prompt_tags = (matched_tags + remaining_tags)[:2]
            tags = "、".join(prompt_tags)
            layer3_hints = self._category_layer3_hints(info, text)
            category_layer3_hints[cat_name] = layer3_hints
            subject_list = [str(x) for x in info.get("subjects", []) if str(x).strip()]
            category_subjects[cat_name] = subject_list
            subjects = "、".join(subject_list[:2]) + ("…" if len(subject_list) > 2 else "")
            review = bool(info.get("manual_review"))
            review_hint = "；人工拆分复核：是" if review else ""
            hint_text = (
                f"；三级口语线索：{'、'.join(layer3_hints)}"
                if layer3_hints else ""
            )
            cat_list.append(
                f"【{cat_name}】词：{tags}；科目：{subjects}"
                f"{hint_text}{review_hint}"
            )
            cat_relevance.append(
                len(matched_tags) * 10 + len(layer3_hints) * 3
            )

        # Context budget: rank relevant categories first, then cap both count
        # and characters. This keeps 12K context safe with output/template
        # headroom and avoids dropping a matching category in long prompts.
        order = sorted(
            range(len(cat_list)),
            key=lambda i: (cat_relevance[i], -i),
            reverse=True,
        )
        kept_indices = []
        used_chars = 0
        for index in order:
            line = cat_list[index]
            if len(kept_indices) >= MAX_PROMPT_CATEGORIES:
                break
            # Reserve up to four characters for “99.” numbering. A category
            # line is atomic: never show a partial line while validating the
            # complete subject set behind it.
            required = len(line) + 5
            if used_chars + required > MAX_PROMPT_CHARS:
                continue
            kept_indices.append(index)
            used_chars += required
        dropped = len(cat_list) - len(kept_indices)
        cat_list = [
            f"{position}.{cat_list[index]}"
            for position, index in enumerate(kept_indices, start=1)
        ]
        if dropped:
            cat_list.append(f"（其余{dropped}个分类未列入本次候选，不得推荐清单外分类）")

        cat_text = "\n".join(cat_list)
        prompt_categories = {}
        for index in kept_indices:
            name, info = usable_categories[index]
            copied = dict(info)
            subjects = list(category_subjects[name])
            copied["subjects"] = subjects[:2]
            prompt_categories[name] = copied
        prompt_user_text = str(text or "")[:MAX_PROMPT_USER_CHARS]
        if len(str(text or "")) > MAX_PROMPT_USER_CHARS:
            prompt_user_text += "…"

        prompt = f"""你是会计费用分类助手。词库共{len(categories)}个分类，本次按语义相关度提供{len(kept_indices)}个候选分类及其关键词：

{cat_text}

规则：
1. 在内部检查上述每一个分类，不要输出检查过程或思考过程
2. 返回最相关且确有可能的分类，最多{max_results}项，宁可适当多选但不要加入明显无关项
3. category和subject必须逐字使用同一分类下已有的分类名和可选科目
4. rule_basis说明摘要与该分类关键词或规则的关系，不超过24个汉字
5. reason说明为什么推荐这个具体科目，不超过16个汉字
6. 优先推荐体现“买了什么、卖了什么、发生了什么成本费用”的业务内容科目
7. 付款方式、收款账户、老板或股东垫付通常是对方科目线索，不得覆盖同时出现的商品、服务、收入或费用内容；只有原句本身就是借款、还款、出资或纯往来款时，才把资产、负债、权益科目作为首选
8. 出现平台净额结算、代扣税费或退款同时扣费时，必须选择标有“人工拆分复核：是”的分类，不得把净到账额直接判断为收入
9. 每项四个字段都必须有值，只输出合法JSON数组，不要Markdown、解释或其他文字
        10. 站在本企业卖方角度：“客户收到商品并把货款/微信转给公司”是主营业务收入（5001），不得推荐业务招待或其他业务收入（5051）；只有本企业买茶酒礼品送客户或请客消费才是业务招待
        11. “支付/付给某供应商……上一批/以前……货款”是本企业付款偿还应付账款，不得推荐库存商品；只有明确写新采购/购入/进货入库才选库存商品
        12. 计提折旧、摊销优先推荐累计折旧或累计摊销，不要因为出现固定资产名称就选固定资产原值
        13. 仓库货架、包装箱、包装物、低值易耗品优先推荐周转材料；不要只因为能长期使用就选固定资产
        14. 每个对象只写一个reason字段，不要重复，数组必须在输出预算内完整闭合
        15. 给千川、巨量千川、DOU+、投流账户充值或投放属于销售费用-平台推广投流，不属于平台带货佣金收入
        16. 收银台、办公室长期使用的电脑和其他设备购置选固定资产，不因放在办公室就选办公费；纸笔等低值耗材才选办公费
        17. 计提员工工资、奖金、社保、公积金选应付职工薪酬，不要误判为职工教育经费或培训费
        18. 如果分类中展示的是具体明细科目，subject必须完整抄写该明细科目全称，不能只写父科目
        19. “老板自己先掏钱给公司买了办公软件会员/办公用品”首选5602管理费用-办公费等内容费用或资产，老板垫付是对方科目线索，不得只推荐2241其他应付款
        20. 没有出现抖音、快手、视频号、小红书、B站、淘宝等平台名称的普通销售退货，选【销售退回】分类，不要选平台退款扣费拆分
格式：[{{"category": "分类名", "subject": "可选科目", "rule_basis": "规则关联依据", "reason": "推荐该科目的理由"}}]
用户业务原话：「{prompt_user_text}」
JSON："""
        if len(prompt) > MAX_PROMPT_TOTAL_CHARS:
            raise SemanticModelError("本地分类提示词超出安全上下文预算，已停止请求")

        retry_hint = (
            "\n上一次输出不是完整合法的JSON数组。请立即重答："
            "只输出1个对象，不要重复字段，reason只写一次，必须以 ] 结束。\nJSON："
        )
        if forced_review_categories:
            ai_cats = []
            for category in forced_review_categories:
                forced_info = categories[category]
                ai_cats.append({
                    "category": category,
                    "subject": next(iter(forced_info.get("subjects", [])), ""),
                    "rule_basis": "摘要命中平台多科目强制拆分规则",
                    "reason": "结算项目必须逐项拆分",
                })
        else:
            ai_cats = None
            last_format_error: Optional[SemanticModelError] = None
            for attempt in range(2):
                try:
                    request_prompt = prompt if attempt == 0 else prompt + retry_hint
                    kwargs = {} if attempt == 0 else {"max_tokens": 160, "temperature": 0.0}
                    result = self.runner.complete(request_prompt, **kwargs)
                    if result.get("finish_reason") == "length":
                        raise SemanticModelError("本地模型输出达到长度上限，JSON数组被截断")
                    ai_cats = _parse_ai_json_array(result.get("text", ""))
                    break
                except SemanticModelError as exc:
                    last_format_error = exc
                    continue
                except Exception as exc:
                    raise SemanticModelError(f"本地模型查询失败：{exc}") from exc
            if ai_cats is None:
                raise last_format_error or SemanticModelError("本地模型返回格式无法解析")

        # 后验校验并组装结果
        results = []
        seen = set()
        missing_review_subjects = []
        has_manual_review = bool(forced_review_categories)
        processed_forced_categories = set()
        resolution_categories = categories if forced_review_categories else prompt_categories

        for ac in ai_cats:
            if not isinstance(ac, dict):
                continue
            raw_ai_cat = str(ac.get("category") or "")
            ai_cat = raw_ai_cat if forced_review_categories else raw_ai_cat.strip()
            ai_subject = str(ac.get("subject") or "").strip()
            model_rule_basis = str(ac.get("rule_basis") or "").strip()
            reason = str(ac.get("reason") or "").strip()

            # Forced review categories bypass model-output recovery so that
            # an invalid/empty configuration cannot be silently skipped.
            if forced_review_categories:
                cat_info = categories.get(ai_cat)
                resolved_ai_subject = None
            else:
                # Resolve decorated names such as 【出差】 or a full subject label.
                ai_cat, cat_info, resolved_ai_subject = self._resolve_ai_category(
                    ai_cat, ai_subject, resolution_categories, text=text
                )

            if not cat_info:
                if forced_review_categories:
                    raise SemanticModelError(
                        f"强制复核分类在组装阶段丢失：{ai_cat}"
                    )
                continue
            if _is_industry_template_category(ai_cat, cat_info):
                if forced_review_categories:
                    raise SemanticModelError(
                        f"强制复核分类不得按行业模板跳过：{ai_cat}"
                    )
                continue

            tags = [str(tag).strip() for tag in cat_info.get("tags", []) if str(tag).strip()]
            matched_tags = [
                tag for tag in tags
                if len(tag) >= 2 and tag.lower() in text.lower()
            ]
            layer3_hints = category_layer3_hints.get(ai_cat, [])
            matched_layer3 = [
                term for term in layer3_hints if term.casefold() in text.casefold()
            ]
            allowed_subjects = [
                str(subject).strip()
                for subject in cat_info.get("subjects", [])
                if str(subject).strip()
            ]
            manual_review_required = bool(cat_info.get("manual_review"))
            has_manual_review = has_manual_review or manual_review_required
            review_message = str(cat_info.get("review_message", "")).strip()
            resolved_ai_subject = resolved_ai_subject or self._resolve_ai_subject(
                ai_subject, allowed_subjects
            )
            resolved_ai_subject = self._prefer_specific_subject(
                resolved_ai_subject, allowed_subjects
            )
            if manual_review_required:
                if ai_subject and not resolved_ai_subject:
                    if forced_review_categories:
                        raise SemanticModelError(
                            f"人工复核分类「{ai_cat}」的模型科目不在允许集合：{ai_subject}"
                        )
                    selected_subjects = []
                elif forced_review_categories:
                    selected_subjects = allowed_subjects
                elif not resolved_ai_subject:
                    selected_subjects = []
                else:
                    # Ordinary model output may only use the first two
                    # subjects that were actually shown in the prompt. Full
                    # expansion is reserved for the explicit forced-review
                    # path whose business trigger was independently matched.
                    shown_subjects = category_subjects.get(ai_cat, [])[:2]
                    selected_subjects = (
                        [resolved_ai_subject]
                        if resolved_ai_subject in shown_subjects else []
                    )
            elif resolved_ai_subject:
                selected_subjects = [resolved_ai_subject]
            else:
                # Never invent a default subject such as 1001 库存现金.
                selected_subjects = []

            # 查找分类下的科目
            for subj_name in selected_subjects:
                result_key = (ai_cat, subj_name)
                if result_key in seen:
                    continue
                seen.add(result_key)
                record = self._find_vocab_record(subj_name)
                if not record and manual_review_required:
                    missing_review_subjects.append(subj_name)
                if record:
                    vocabulary_rule = (
                        record.get("logic")
                        or record.get("distinction_rule")
                        or record.get("law")
                        or ""
                    )
                    if matched_tags:
                        category_basis = f"摘要命中分类词：{'、'.join(matched_tags[:5])}"
                    else:
                        category_basis = f"分类关键词范围：{'、'.join(tags[:6])}"
                    rule_parts = [category_basis]
                    if matched_layer3:
                        rule_parts.append(
                            f"三级口语词：{'、'.join(matched_layer3[:4])}"
                        )
                    if model_rule_basis:
                        rule_parts.append(f"模型对照：{model_rule_basis}")
                    if vocabulary_rule:
                        rule_parts.append(f"词库规则：{vocabulary_rule[:100]}")
                    if manual_review_required and review_message:
                        rule_parts.append(f"拆分要求：{review_message}")
                    rule_basis = "；".join(rule_parts)
                    recommendation_reason = reason or f"摘要语义符合「{ai_cat}」分类"
                    enriched_record = dict(record)
                    enriched_record.update({
                        "match_type": "ai_suggested",
                        "matched_word": ai_cat,
                        "score": 100,
                        "rule_category": ai_cat,
                        "rule_basis": rule_basis,
                        "model_rule_basis": model_rule_basis,
                        "recommendation_reason": recommendation_reason,
                        "manual_review_required": manual_review_required,
                        "review_message": review_message,
                        "posting_eligible": not manual_review_required,
                        "eligibility_basis": (
                            "人工复核后方可入账" if manual_review_required
                            else "模型推荐且科目在展示清单内"
                        ),
                    })
                    results.append({
                        "record": enriched_record,
                        "match_type": "ai_suggested",
                        "matched_word": ai_cat,
                        "score": 100,  # AI建议的基础分数
                        "category": ai_cat,
                        "rule_category": ai_cat,
                        "rule_basis": rule_basis,
                        "model_rule_basis": model_rule_basis,
                        "matched_rule_terms": matched_tags[:5],
                        "matched_layer3_terms": matched_layer3[:4],
                        "recommendation_reason": recommendation_reason,
                        "reason": recommendation_reason,
                        "manual_review_required": manual_review_required,
                        "review_message": review_message,
                        "posting_eligible": not manual_review_required,
                        "eligibility_basis": (
                            "人工复核后方可入账" if manual_review_required
                            else "模型推荐且科目在展示清单内"
                        ),
                    })
                    if forced_review_categories:
                        processed_forced_categories.add(ai_cat)

        if missing_review_subjects:
            raise SemanticModelError(
                "强制复核科目未完整配置："
                + "、".join(sorted(set(missing_review_subjects)))
            )
        if forced_review_categories and processed_forced_categories != set(forced_review_categories):
            missing = sorted(set(forced_review_categories) - processed_forced_categories)
            raise SemanticModelError(
                "强制复核分类未完整处理：" + "、".join(missing)
            )
        if forced_review_categories and not results:
            raise SemanticModelError("强制复核分类没有可用的科目映射")
        return results if has_manual_review else results[:max_results]

    @_serialized_matcher_call
    def match(self, text: str) -> list:
        """
        综合匹配策略
        1. 精确词库匹配
        2. 规则未命中时，由AI遍历全部语义分类
        """
        # Step 1: 精确匹配
        exact_results = self.match_rules(text)
        if exact_results:
            return exact_results

        # Step 2: 不做规则候选预筛，直接让模型判断全部分类
        ai_results = self.match_with_ai(text)
        return ai_results
