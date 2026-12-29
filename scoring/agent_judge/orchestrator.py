#!/usr/bin/env python3
"""BidBench 纯流程控制工作组织者（orchestrator.py · cross_panel_v4）。

架构铁律（严禁任何评标业务判断或边缘启发式写死在 Python 中）：
1. Python 仅负责：文档脱敏渲染、独立只读沙盒编排、静态 JSON Schema 校验、逐页/全文引文回查、
   多评委算术汇总（主观项取均值 / 客观项与红牌双钥核定）与标准误/名次区间计算。
2. 所有评标专业判断、跨卷口径提炼、分歧案卷中性编排与双钥证据核定 100% 交由 `agents/*.md` 独立会话执行；
   每次调用均通过静态 Schema 约束输出，仅传固定触发短语 `按 AGENTS.md 执行。`。
"""

from __future__ import annotations

import argparse
from collections import Counter
import concurrent.futures
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import random
import re
import secrets
import signal
import itertools
import unicodedata
from fractions import Fraction
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scoring.agent_judge.doc_prep import (  # noqa: E402
    extract_media_ocr_corpus,
    load_brand_redactor,
    prepare_anonymous_submission,
    prepare_tender_bundle,
)
from scoring.doc_parser import sha256_file  # noqa: E402

AGENT_DIR = Path(__file__).resolve().parent
SCHEMAS_DIR = AGENT_DIR / "schemas"
AGENTS_DIR = AGENT_DIR / "agents"
REDACTION_JSON = REPO_ROOT / "scoring" / "brand_redaction.json"
CODEX_EXEC_TRIGGER = "按 AGENTS.md 执行。"
AGY_MODEL = "gemini-4-neon-xhigh"
AGY_ALLOWED_TOOLS = frozenset({"read_file"})
AGY_EXEC_TRIGGER_TEMPLATE = (
    "工作目录为 {sb}。只允许使用 read_file 读取该目录内文件，禁止写入文件、禁止执行终端命令、禁止访问该目录外路径。"
    "先读取 {sb}/AGENTS.md、{sb}/file_index.json 与 {sb}/output_schema.json，严格按 AGENTS.md 执行，最后仅输出符合 output_schema.json 的纯 JSON。"
)
SANDBOX_EXCLUDE_FILES = frozenset({"submission_structured.txt"})
PIPELINE_ARCH_VERSION = "cross_panel_v4"
PIPELINE_RELEASE_VERSION = "v4.2.3"

DEFAULT_CODEX_TIMEOUT_SEC = int(os.environ.get("BIDBENCH_CODEX_TIMEOUT_SEC", "2700") or "2700")
ENV_WHITELIST = {
    "PATH", "HOME", "CODEX_HOME", "CODEX_ACCESS_TOKEN", "OPENAI_API_KEY",
    "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "USER", "LOGNAME", "SYSTEMROOT",
}
IMMUTABLE_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
SKIP_SCRUB_KEYS = {
    "item_id", "unit_id", "rule_id", "anon_id", "check_id",
    "target_id", "id", "thread_id", "session_id",
}
BASE64_DATA_URI_RE = re.compile(r"data:image/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=]+")
PAGE_MARKER_RE = re.compile(r"===\s*\[[^\]]*?第\s*(\d+)\s*页[^\]]*?\]\s*===")

_RATE_LIMIT_LOCK = threading.Lock()
_RATE_LIMIT_COOLDOWN_UNTIL = 0.0
_VISION_ALERTS_LOCK = threading.Lock()
_VISION_BRAND_ALERTS: list[dict[str, Any]] = []
_ACTIVE_TENDER_ALLOW_BLOB = ""


class QuotaExhaustedError(RuntimeError):
    """订阅或账户配额周期耗尽，立即止损。"""


class NonRetryableSchemaError(RuntimeError):
    """静态 JSON Schema 或请求参数被上游 4xx 拒绝，禁止盲目退避空等。"""


def _dec(val: float | int | str | Decimal) -> Decimal:
    if isinstance(val, Decimal):
        return val
    return Decimal(str(val))


def round_dec_2(val: Decimal | float) -> float:
    return float(_dec(val).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def round_score_100(val: Decimal | float) -> float:
    return float(_dec(val).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_agents_bundle_sha256(agents_dir: Path = AGENTS_DIR) -> str:
    md_files = sorted(p for p in agents_dir.glob("*.md") if p.is_file())
    if not md_files:
        raise FileNotFoundError(f"未找到任何裁判角色规则文件: {agents_dir}")
    agg = hashlib.sha256()
    for p in md_files:
        agg.update(f"{p.name}:{sha256_file(p)}\n".encode("utf-8"))
    return agg.hexdigest()


def compute_schemas_bundle_sha256(schemas_dir: Path = SCHEMAS_DIR) -> str:
    sc_files = sorted(p for p in schemas_dir.glob("*.json") if p.is_file())
    if not sc_files:
        raise FileNotFoundError(f"未找到任何 Schema 文件: {schemas_dir}")
    agg = hashlib.sha256()
    for p in sc_files:
        agg.update(f"{p.name}:{sha256_file(p)}\n".encode("utf-8"))
    return agg.hexdigest()


def compute_pipeline_code_commitment(panel_cfg: dict[str, Any]) -> str:
    agg = hashlib.sha256()
    agg.update(f"arch:{PIPELINE_ARCH_VERSION}\n".encode("utf-8"))
    agg.update(f"release:{PIPELINE_RELEASE_VERSION}\n".encode("utf-8"))
    agg.update(f"agents:{compute_agents_bundle_sha256()}\n".encode("utf-8"))
    agg.update(f"schemas:{compute_schemas_bundle_sha256()}\n".encode("utf-8"))
    agg.update(f"orchestrator:{sha256_file(Path(__file__).resolve())}\n".encode("utf-8"))
    agg.update(f"panel_cfg:{json.dumps(panel_cfg, sort_keys=True)}\n".encode("utf-8"))
    return agg.hexdigest()


def normalize_for_quote_match(text: str) -> str:
    # Preserve numeric token boundaries across list markers, table cells and rows.
    text = re.sub(r"([①-⑳])(?=\d)", r"\1 ", text)
    s = PAGE_MARKER_RE.sub("", unicodedata.normalize("NFKC", text).replace("−", "-"))
    s = re.sub(r"\[(?:P\d+|TABLE[^\]]*|IMAGE[^\]]*|HEADER_FOOTER)\]", "", s)
    return " ".join(re.sub(r"[^\w\u4e00-\u9fff+.%≤≥<>-]+", "", part).lower()
                    for part in re.split(r"(?<=[\d%])[^\w+.%≤≥<>-]+(?=\d)", s))


def build_page_corpus_index(pages_txt: str) -> dict[int, str]:
    """按页号建立归一化文本索引，供逐页引文定位核验。"""
    index: dict[int, str] = {}
    parts = PAGE_MARKER_RE.split(pages_txt)
    # split 结果: [preamble, page_no_1, body_1, page_no_2, body_2, ...]
    for i in range(1, len(parts) - 1, 2):
        try:
            pno = int(parts[i])
        except ValueError:
            continue
        index[pno] = normalize_for_quote_match(parts[i + 1])
    return index


def quote_term_matches(term, corpus):
    left = r"(?<![\d.+%≤≥<>-])" if term[:1].isdigit() else ""
    right = r"(?![\d.%])" if term[-1:].isdigit() else ""
    if not (left or right):
        return bool(term) and term in corpus
    return re.search(left + re.escape(term) + right, corpus) is not None


def verify_quote_in_corpus(quote: str | None, corpus_norm: str) -> bool:
    raw = (quote or "").strip()
    if not raw:
        return False
    segs = [normalize_for_quote_match(seg) for seg in re.split(r"(?:\.{3,}|…+|\n+)", raw) if seg.strip()]
    valid = [s for s in segs if len(s) >= 4] or [s for s in segs if len(s) >= 2]
    return bool(valid) and all(quote_term_matches(s, corpus_norm) for s in valid)


def verify_quote_with_page(
    quote: str | None,
    page: int | None,
    page_index: dict[int, str],
    full_corpus_norm: str,
) -> tuple[bool, bool]:
    """返回 (是否在全卷语料命中, 是否在标注页 p±1 局部命中)。"""
    raw = (quote or "").strip()
    if not raw:
        return False, False
    in_full = verify_quote_in_corpus(raw, full_corpus_norm)
    if not in_full:
        return False, False
    if page is None or not page_index:
        return True, False
    window = "".join(page_index.get(p, "") for p in (page - 1, page, page + 1))
    in_page = verify_quote_in_corpus(raw, window) if window else False
    return True, in_page


def resolve_codex_bin() -> str:
    for cand in (
        os.environ.get("CODEX_BIN", "").strip(),
        "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
        shutil.which("codex") or "",
    ):
        if cand and Path(cand).exists():
            return cand
    raise FileNotFoundError("未找到 codex 可执行文件，请安装 @openai/codex 或设置 CODEX_BIN。")


def detect_codex_auth_channel(codex_bin: str) -> str:
    clean_env = {k: v for k, v in os.environ.items() if k in ENV_WHITELIST}
    clean_env.setdefault("LANG", "en_US.UTF-8")
    try:
        out = subprocess.run(
            [codex_bin, "login", "status"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=clean_env,
            timeout=15,
        ).stdout.lower()
        if "chatgpt" in out:
            return "chatgpt_subscription"
        if "api key" in out or "api_key" in out:
            return "openai_api_key"
    except Exception:
        pass
    if os.environ.get("CODEX_ACCESS_TOKEN", "").strip():
        return "chatgpt_subscription"
    if os.environ.get("OPENAI_API_KEY", "").strip():
        return "openai_api_key"
    return "unknown"


def run_codex_preflight(codex_bin: str, model: str, service_tier: str | None = None) -> str:
    clean_env = {k: v for k, v in os.environ.items() if k in ENV_WHITELIST}
    clean_env.setdefault("LANG", "en_US.UTF-8")
    channel = detect_codex_auth_channel(codex_bin)
    with tempfile.TemporaryDirectory(prefix="bb_preflight_") as td:
        tok = f"BB_SANDBOX_OK_{secrets.token_hex(6)}"
        (Path(td) / "preflight_probe.txt").write_text(tok + "\n", encoding="utf-8")
        out_p = Path(td) / "_out.txt"
        cmd = [
            codex_bin, "exec", "--ephemeral", "--ignore-user-config", "--ignore-rules",
            "--skip-git-repo-check", "-s", "read-only", "-c", 'approval_policy="never"',
            "-m", model, "-c", 'model_reasoning_effort="low"',
        ]
        if service_tier:
            cmd += ["-c", f'service_tier="{service_tier}"']
        cmd += ["-o", str(out_p), "-C", td, "-"]
        proc = subprocess.run(
            cmd,
            input="Run `cat preflight_probe.txt` and reply with its exact contents.",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=clean_env,
            timeout=120,
        )
        reply = out_p.read_text(encoding="utf-8", errors="ignore").strip() if out_p.exists() else ""
        if proc.returncode != 0 or tok not in reply:
            raise RuntimeError(f"Codex 沙盒预检失败 (rc={proc.returncode}): {(proc.stderr or proc.stdout)[-800:]}")
    return channel


def copy_or_hardlink_tree(src: Path, dst: Path, *, exclude_names: frozenset[str] = frozenset()) -> None:
    """控制文件与文本独立物理拷贝并设 0444 只读（绝不与主仓共享 inode），海量页图硬链接。"""
    def _stage(sf: Path, df: Path) -> None:
        if sf.name in exclude_names:
            return
        df.parent.mkdir(parents=True, exist_ok=True)
        if sf.suffix.lower() in IMMUTABLE_IMAGE_EXTS:
            try:
                os.link(sf, df)
                return
            except OSError:
                pass
        shutil.copy2(sf, df)
        try:
            os.chmod(df, 0o444)
        except OSError:
            pass

    if src.is_file():
        _stage(src, dst)
        return
    dst.mkdir(parents=True, exist_ok=True)
    for root, dirs, files in os.walk(src):
        rel = Path(root).relative_to(src)
        for d in dirs:
            (dst / rel / d).mkdir(parents=True, exist_ok=True)
        for fn in files:
            _stage(Path(root) / fn, dst / rel / fn)


def _find_non_tender_brand_hits(text: str, brand_pats: list[re.Pattern[str]], allow_blob: str) -> list[str]:
    if not text:
        return []
    scrubbed = BASE64_DATA_URI_RE.sub("data:image/scrubbed", text)
    hits: list[str] = []
    for bp in brand_pats:
        for m in bp.finditer(scrubbed):
            tok = m.group(0)
            if allow_blob and tok.lower() in allow_blob:
                continue
            if tok not in hits:
                hits.append(tok)
    return hits


def _scrub_obj_brands(obj: Any, brand_pats: list[re.Pattern[str]], repl: str, allow_blob: str) -> Any:
    if isinstance(obj, str):
        if not obj or obj.startswith("data:image/"):
            return obj
        out = obj
        for bp in brand_pats:
            out = bp.sub(lambda m: m.group(0) if (allow_blob and m.group(0).lower() in allow_blob) else repl, out)
        return out
    if isinstance(obj, list):
        return [_scrub_obj_brands(x, brand_pats, repl, allow_blob) for x in obj]
    if isinstance(obj, dict):
        return {k: (v if k in SKIP_SCRUB_KEYS else _scrub_obj_brands(v, brand_pats, repl, allow_blob)) for k, v in obj.items()}
    return obj


def _extract_jsonl_error_tail(events_path: Path) -> str:
    if not events_path.is_file():
        return ""
    msgs: list[str] = []
    for ln in events_path.read_text(encoding="utf-8", errors="ignore").splitlines()[-25:]:
        if not ln.startswith("{"):
            continue
        try:
            ev = json.loads(ln)
        except Exception:
            continue
        if ev.get("type") == "error" and ev.get("message"):
            msgs.append(str(ev["message"]))
        elif ev.get("type") == "turn.failed" and isinstance(ev.get("error"), dict) and ev["error"].get("message"):
            msgs.append(str(ev["error"]["message"]))
    return "\n".join(dict.fromkeys(msgs))[-1200:]


PI_MODEL = "google-ai-ultra/gemini-4-neon"
PI_AUTH_LOCK = threading.Lock()
MAIN_PROJECT = Path("/Volumes/Extreme Pro/Projects/bidbench_gemini")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")


def check_schema(data, path):
    types = {dict: "object", list: "array", str: "string", bool: "boolean",
             int: "integer", float: "number", type(None): "null"}

    def validate(value, schema, loc):
        if "anyOf" in schema:
            for option in schema["anyOf"]:
                try:
                    validate(value, option, loc)
                    break
                except ValueError:
                    continue
            else:
                raise ValueError(f"{loc}: anyOf")
        actual = types.get(type(value))
        allowed = schema.get("type", actual)
        allowed = allowed if isinstance(allowed, list) else [allowed]
        if actual not in allowed and not (actual == "integer" and "number" in allowed):
            raise ValueError(f"{loc}: type")
        if actual == "number" and not math.isfinite(value):
            raise ValueError(f"{loc}: nonfinite number")
        if "enum" in schema and not any(value == x and isinstance(value, bool) == isinstance(x, bool) for x in schema["enum"]):
            raise ValueError(f"{loc}: enum")
        if actual == "object":
            props = schema.get("properties", {})
            if missing := set(schema.get("required", [])) - value.keys():
                raise ValueError(f"{loc}: required {sorted(missing)}")
            if schema.get("additionalProperties") is False and value.keys() - props.keys():
                raise ValueError(f"{loc}: additionalProperties")
            for key in value.keys() & props.keys():
                validate(value[key], props[key], f"{loc}.{key}")
        if actual == "array" and "items" in schema:
            for i, elem in enumerate(value):
                validate(elem, schema["items"], f"{loc}[{i}]")
    validate(data, read_json(path), path.name)


class PiIsolationError(RuntimeError):
    pass


class AgyIsolationError(RuntimeError):
    pass


def _agy_cs_post(ls_addr: str, csrf: str, method: str, payload: dict[str, Any], timeout: int = 30) -> dict[str, Any]:
    u = urlsplit("//" + ls_addr)
    if u.hostname not in ("127.0.0.1", "::1", "localhost") or not u.port:
        raise AgyIsolationError(f"Agy non-local endpoint rejected: {ls_addr}")
    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=timeout)
    try:
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        }
        conn.request("POST", f"/product.v1.ConversationService/{method}", json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        if resp.status != 200:
            low = raw.lower()
            if resp.status in (401, 403) or "unauthenticated" in low or "unauthorized" in low:
                raise PermissionError(f"Agy ConversationService HTTP {resp.status}: {raw[:300]}")
            if resp.status == 429 and re.search(r"monthly|quota|limit|allowance|exhausted", low):
                raise QuotaExhaustedError(f"Agy quota exhausted HTTP {resp.status}: {raw[:300]}")
            raise RuntimeError(f"Agy {method} HTTP {resp.status}: {raw[:300]}")
        return json.loads(raw) if raw.strip() else {}
    finally:
        conn.close()


def _agy_check_path(raw_path: Any, sb_norm: str, *, sb_live: Path | None = None) -> None:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise AgyIsolationError("Agy missing path")
    p = raw_path.strip()
    if p.startswith(("~", "file:")) or ".." in Path(p).parts:
        raise AgyIsolationError("Agy path escape")
    if sb_norm.startswith("/private/var/") and p.startswith("/var/"):
        p = "/private" + p
    cand = os.path.normpath(p if os.path.isabs(p) else os.path.join(sb_norm, p))
    if cand != sb_norm and not cand.startswith(sb_norm.rstrip("/") + "/"):
        raise AgyIsolationError("Agy path escape")
    if sb_live is not None:
        resolved = Path(cand).resolve()
        if not resolved.is_relative_to(sb_live):
            raise AgyIsolationError("Agy path escape")


def parse_agy_transcript(
    lines,
    *,
    expected_model: str = AGY_MODEL,
    sb: Path | None = None,
    secrets_to_hide=(),
) -> tuple[str, dict[str, Any]]:
    cid = None
    sb_norm = str(Path(sb).resolve()) if sb is not None else None
    sb_live = Path(sb).resolve() if sb is not None else None
    final = None
    err_tail = ""
    for line in lines:
        if not line.strip():
            continue
        if any(tok and tok in line for tok in secrets_to_hide):
            raise AgyIsolationError("Agy credential in stream")
        ev = json.loads(line)
        kind = ev.get("type")
        if kind == "agy.session":
            if cid is not None or not isinstance(ev.get("conversation_id"), str) or not ev["conversation_id"].strip():
                raise ValueError("Agy session header invalid")
            cid = ev["conversation_id"].strip()
            hdr_sb = str(ev.get("sandbox_root") or "").strip()
            if not hdr_sb:
                raise AgyIsolationError("Agy missing sandbox_root")
            if sb_norm is not None and os.path.normpath(hdr_sb) != os.path.normpath(sb_norm):
                raise AgyIsolationError("Agy sandbox_root mismatch")
            sb_norm = os.path.normpath(hdr_sb)
        elif kind == "PLANNER_RESPONSE":
            model = ev.get("model")
            if model != expected_model:
                raise AgyIsolationError(f"Agy model mismatch: {model!r} != {expected_model!r}")
            for tc in (ev.get("tool_calls") or []):
                name = tc.get("name")
                args = tc.get("args")
                if name not in AGY_ALLOWED_TOOLS or not isinstance(args, dict):
                    raise AgyIsolationError(f"Agy unexpected tool: {name!r}")
                if not sb_norm:
                    raise AgyIsolationError("Agy missing sandbox_root")
                _agy_check_path(args.get("Path"), sb_norm, sb_live=sb_live)
            final = ev
        elif kind in ("ERROR", "error") or ev.get("status") == "ERROR":
            err_tail = line
    if not cid or final is None or final.get("status") != "DONE" or final.get("tool_calls"):
        if err_tail:
            pi_error(err_tail)
            if re.search(r"429|resource.exhausted|rate.limit", err_tail, re.I):
                raise ValueError("Agy transient rate limit")
        raise ValueError("Agy incomplete terminal state")
    raw = str(final.get("content") or "").strip()
    if not raw:
        raise ValueError("Agy empty final content")
    fenced = re.fullmatch(r"\x60{3}(?:json)?\s*(.*?)\s*\x60{3}", raw, re.I | re.S)
    return cid, json.loads(fenced[1] if fenced else raw)


def parse_codex_events(lines) -> tuple[str, dict[str, Any]]:
    tids: list[str] = []
    completed_turns = 0
    last_msg: str | None = None
    for line in lines:
        if not line.strip():
            continue
        ev = json.loads(line)
        kind = ev.get("type")
        if kind == "thread.started":
            tid = ev.get("thread_id")
            if isinstance(tid, str) and tid.strip():
                tids.append(tid.strip())
        elif kind == "turn.completed":
            completed_turns += 1
        elif kind == "item.completed":
            item = ev.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                last_msg = item["text"]
    if len(tids) != 1:
        raise ValueError("invalid Codex thread")
    if completed_turns < 1 or last_msg is None or not last_msg.strip():
        raise ValueError("incomplete Codex terminal state")
    return tids[0], json.loads(last_msg.strip())


def run_isolated_agy(
    *,
    mount_map: dict[str, Path],
    inline_files: dict[str, str] | None = None,
    schema_path: Path,
    out_json_path: Path,
    events_log_path: Path,
    validator: Callable[[dict[str, Any]], None] | None = None,
    timeout_sec: int = DEFAULT_CODEX_TIMEOUT_SEC,
    max_attempts: int = 3,
    case_dir: Path | None = None,
    out_dir: Path | None = None,
) -> dict[str, Any]:
    ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not ls_addr or not csrf:
        raise PermissionError("Antigravity ConversationService unavailable (missing ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN)")
    app_data = Path(os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or (Path.home() / ".gemini" / "antigravity"))
    attempts = events_log_path.parent / "attempts"
    attempts.mkdir(parents=True, exist_ok=True)
    out_json_path.parent.mkdir(parents=True, exist_ok=True)
    stem = events_log_path.name.removesuffix(".events.jsonl")

    for attempt in range(1, max_attempts + 1):
        with tempfile.TemporaryDirectory(prefix="bb_agy_sb_") as tmp:
            sb = Path(tmp).resolve()
            for key, src in mount_map.items():
                if Path(key).name != key or src.is_symlink():
                    raise AgyIsolationError("unsafe mount")
                if src.is_dir() and any(p.is_symlink() for p in src.rglob("*")):
                    raise AgyIsolationError("symlink in mount")
                copy_or_hardlink_tree(src, sb / key, exclude_names=SANDBOX_EXCLUDE_FILES)
            for key, value in (inline_files or {}).items():
                if Path(key).name != key or (sb / key).exists():
                    raise AgyIsolationError("unsafe inline file")
                fp = sb / key
                fp.write_text(value, encoding="utf-8")
                try:
                    os.chmod(fp, 0o444)
                except OSError:
                    pass
            if list(sb.rglob("*.md")) != [sb / "AGENTS.md"]:
                raise AgyIsolationError("expected AGENTS.md only")
            shutil.copyfile(schema_path, sb / "output_schema.json")
            file_list = sorted(p.relative_to(sb).as_posix() for p in sb.rglob("*") if p.is_file())
            write_json(sb / "file_index.json", {"files": file_list})

            log_path = attempts / f"{stem}.{attempt}.jsonl"
            started = datetime.now(timezone.utc)
            cid = ""
            try:
                created = _agy_cs_post(ls_addr, csrf, "CreateConversation", {
                    "title": f"BidBench {stem}",
                    "model": AGY_MODEL,
                    "tags": ["bidbench-judge"],
                    "prompt": [{"text": AGY_EXEC_TRIGGER_TEMPLATE.format(sb=sb)}],
                })
                conv = created.get("conversation") or created
                cid = str(conv.get("id") or "").strip()
                if not cid:
                    raise RuntimeError(f"Agy CreateConversation returned no id: {created}")

                deadline = time.monotonic() + timeout_sec
                state_str = "RUN_STATE_RUNNING"
                poll_errs = 0
                while time.monotonic() < deadline:
                    time.sleep(2.0)
                    try:
                        g = _agy_cs_post(ls_addr, csrf, "GetConversation", {"conversationId": cid})
                        poll_errs = 0
                    except (OSError, http.client.HTTPException):
                        poll_errs += 1
                        if poll_errs >= 4:
                            raise
                        continue
                    state_str = str(((g.get("conversation") or g).get("state") or {}).get("runState") or "")
                    if state_str == "RUN_STATE_IDLE":
                        break

                if state_str != "RUN_STATE_IDLE":
                    try:
                        _agy_cs_post(ls_addr, csrf, "CancelConversation", {"conversationId": cid}, timeout=15)
                    except Exception:
                        pass
                    raise RuntimeError(f"Agy session timeout ({timeout_sec}s): {events_log_path.name} cid={cid[:8]}")

                tr_dir = app_data / "brain" / cid / ".system_generated" / "logs"
                tr_p = tr_dir / "transcript_full.jsonl"
                for _ in range(10):
                    if tr_p.is_file() and tr_p.stat().st_size > 0:
                        break
                    alt = tr_dir / "transcript.jsonl"
                    if alt.is_file() and alt.stat().st_size > 0:
                        tr_p = alt
                        break
                    time.sleep(0.3)
                if not tr_p.is_file():
                    raise RuntimeError(f"Agy transcript missing: cid={cid[:8]}")

                header = {"type": "agy.session", "conversation_id": cid, "sandbox_root": str(sb), "requested_model": AGY_MODEL}
                slim_lines = [json.dumps(header, ensure_ascii=False)]
                for raw_ln in tr_p.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not raw_ln.strip():
                        continue
                    if csrf in raw_ln:
                        raise AgyIsolationError("Agy credential in stream")
                    slim_lines.append(json.dumps(slim_pi_event(json.loads(raw_ln)), ensure_ascii=False))
                log_path.write_text("\n".join(slim_lines) + "\n", encoding="utf-8")

                _, data = parse_agy_transcript(slim_lines, expected_model=AGY_MODEL, sb=sb, secrets_to_hide=[csrf])
                if not events_log_path.name.startswith("stage1_"):
                    data = scrub_pi_result(data, _ACTIVE_TENDER_ALLOW_BLOB, log_path)
                check_schema(data, schema_path)
                if validator:
                    validator(data)
                end = datetime.now(timezone.utc)
                with log_path.open("a", encoding="utf-8") as af:
                    print(json.dumps(dict(type="bidbench.telemetry", attempt=attempt,
                         started_at_utc=started.isoformat(), finished_at_utc=end.isoformat(),
                         elapsed_sec=round((end - started).total_seconds(), 2))), file=af)
                shutil.copyfile(log_path, events_log_path)
                write_json(out_json_path, data)
                return data
            except (ValueError, KeyError) as exc:
                print(f"[Agy] {events_log_path.name} attempt {attempt}/{max_attempts}: {exc}", flush=True)
                if attempt == max_attempts:
                    raise
                if "transient rate limit" in str(exc):
                    time.sleep(15 * attempt)
            finally:
                if cid:
                    try:
                        _agy_cs_post(ls_addr, csrf, "UpdateConversation", {"conversationId": cid, "annotations": {"archived": True}}, timeout=15)
                    except Exception:
                        pass


def seatbelt_profile(sb, agent, executables, case_dir=None, out_dir=None):
    def paths(items):
        return " ".join(f"(subpath {json.dumps(str(p))})" for p in items)
    denied = [MAIN_PROJECT, REPO_ROOT, Path.home()/".pi", Path.home()/".codex"]
    denied.extend(Path(p).resolve() for p in (case_dir, out_dir) if p)
    denied += [base / name for base in denied[:2] for name in ("bak", "private_blind_key.json")]
    runtime = ["/System", "/usr/lib", "/usr/share", "/usr/bin", "/bin", "/dev", "/opt/homebrew",
               "/private/etc", "/private/var/run/resolv.conf", "/Library/Preferences/SystemConfiguration"]
    ancestors = " ".join(f'(literal "{p}")' for p in Path(sb).parents)
    return f"""(version 1)
(allow default)
(deny file-read* file-write*)
(allow file-read* {ancestors} (literal "/opt") (literal "/usr"))
(allow file-read-metadata (literal "/etc") (literal "/var") (literal "/private/var/run"))
(allow file-read* {paths([sb, agent, *runtime, *executables])})
(allow file-write* (subpath "{agent}") (literal "/dev/null"))
(deny file-read* {paths(denied)})"""


def pi_error(message):
    if re.search(r"invalid.grant|unauthenticated|unauthorized|authentication failed|no api key|invalid.token|\b401\b|login required", message, re.I):
        raise PermissionError("Pi authentication failed")
    if re.search(r"(monthly|subscription).{0,60}(quota|limit|allowance)|usage limit|insufficient.credit|quota.{0,40}(monthly|subscription)", message, re.I):
        raise QuotaExhaustedError("Pi quota exhausted")


def pi_tool_check(name, args, sb):
    if name not in ("read", "grep", "find", "ls") or not isinstance(args, dict):
        raise PiIsolationError("Pi unexpected tool")
    if not sb or (name == "read" and not any(k in args for k in ("path", "file_path", "filePath"))):
        raise PiIsolationError("Pi missing path")
    for field in ("path", "file_path", "filePath", "cwd", "directory", "glob", "pattern" if name == "find" else "root"):
        if field not in args:
            continue
        value = args[field]
        if not isinstance(value, str) or value.removeprefix("@").startswith(("~", "file:")):
            raise PiIsolationError("Pi path escape")
        dest = (sb / value.removeprefix("@")).resolve()
        if not dest.is_relative_to(sb) or ".." in Path(value).parts:
            raise PiIsolationError("Pi path escape")


def slim_pi_event(obj):
    if isinstance(obj, list):
        return [slim_pi_event(x) for x in obj]
    if isinstance(obj, dict):
        if obj.get("type") == "image" and isinstance(data := obj.get("data"), str):
            obj = dict(obj, data={"length": len(data), "sha256": sha256_bytes(data.encode())})
        return {k: slim_pi_event(v) for k, v in obj.items()}
    if isinstance(obj, str) and (obj.startswith("data:image/") or
                                len(obj) > 1024 and re.fullmatch(r"[a-zA-Z0-9+/=]+", obj)):
        return {"length": len(obj), "sha256": sha256_bytes(obj.encode())}
    return obj


def parse_pi_events(lines, *, log=None, sb=None, secrets_to_hide=()):
    session = final = None
    settled = False
    error = ""
    for line in lines:
        if not line.strip():
            continue
        if any(token and token in line for token in secrets_to_hide):
            raise PiIsolationError("Pi credential in stream")
        event = json.loads(line)
        kind = event["type"]
        if kind == "session":
            if session is not None or not isinstance(event.get("id"), str) or not event["id"].strip():
                raise ValueError("Pi session id")
            session = event["id"]
            if sb and event.get("cwd") and Path(event["cwd"]).resolve() != sb:
                raise PiIsolationError("Pi session cwd mismatch")
            if sb is None and event.get("cwd"):
                sb = Path(event["cwd"]).resolve()
        elif kind == "tool_execution_start":
            pi_tool_check(event["toolName"], event["args"], sb)
        elif kind == "message_end" and event["message"]["role"] == "assistant":
            final = event["message"]
            if (final.get("provider", "google-ai-ultra") != "google-ai-ultra" or
                    final.get("model", "gemini-4-neon") != "gemini-4-neon" or final.get("thinkingLevel", "xhigh") != "xhigh"):
                raise PiIsolationError("Pi model mismatch")
            for block in final["content"]:
                if block["type"] == "toolCall":
                    pi_tool_check(block["name"], block["arguments"], sb)
            settled = False
        elif kind == "agent_settled":
            settled = event.get("aborted") is False
        if log:
            if kind in ("tool_execution_end", "tool_execution_update", "turn_end", "agent_end") or (
                kind in ("message_start", "message_end") and event["message"]["role"] == "toolResult"
            ):
                event = slim_pi_event(event)
            print(json.dumps(event, ensure_ascii=False), file=log)
        if kind in ("error", "auto_retry_start") or (kind == "message_end" and event["message"].get("stopReason") == "error"):
            error = line
    if not session or not settled or not final or final.get("stopReason") != "stop":
        pi_error(error)
        if re.search(r"429|resource.exhausted|rate.limit", error, re.I):
            raise ValueError("Pi transient rate limit")
        raise ValueError("Pi incomplete terminal state")
    raw = "".join(x["text"] for x in final["content"] if x["type"] == "text").strip()
    fenced = re.fullmatch(r"\x60{3}(?:json)?\s*(.*?)\s*\x60{3}", raw, re.I | re.S)
    return session, json.loads(fenced[1] if fenced else raw)


def scrub_pi_result(data, allow_blob, events=None):
    pats, _, repl = load_brand_redactor(REDACTION_JSON)
    text = json.dumps(data, ensure_ascii=False)
    hits = _find_non_tender_brand_hits(text, pats, allow_blob)
    if events:
        event_hits = _find_non_tender_brand_hits(events.read_text(encoding="utf-8"), pats, allow_blob)
        with _VISION_ALERTS_LOCK:
            for source, terms in (("raw_events_jsonl", event_hits), ("stage_output_json", hits)):
                if terms:
                    _VISION_BRAND_ALERTS.append(dict(log_file=events.name, source=source, matched_terms=sorted(set(terms))))
    return _scrub_obj_brands(data, pats, repl, allow_blob) if hits else data


def sync_pi_auth(auth, provider, refreshed):
    if not refreshed:
        return
    with PI_AUTH_LOCK:
        live = read_json(auth)
        cur = live.get(provider)
        if cur and refreshed.get("expires", 0) > cur.get("expires", 0):
            live[provider] = refreshed
            with tempfile.NamedTemporaryFile(dir=auth.parent, mode="w", encoding="utf-8", delete=False) as f:
                json.dump(live, f)
            os.replace(f.name, auth)


def run_isolated_pi(*, mount_map, inline_files=None, schema_path, out_json_path, events_log_path,
                    validator=None, timeout_sec=DEFAULT_CODEX_TIMEOUT_SEC, max_attempts=3, pi_bin=None, case_dir=None, out_dir=None):
    root = Path(tempfile.gettempdir()).resolve()
    if any((d / "AGENTS.md").exists() for d in (root, *root.parents)):
        raise PiIsolationError("ancestor AGENTS.md")
    binary = shutil.which(pi_bin or os.getenv("BIDBENCH_PI_BIN") or "pi")
    node = shutil.which("node")
    if not binary or not node:
        raise FileNotFoundError("pi/node")
    home = Path.home() / ".pi/agent"
    auth = home / "auth.json"
    provider = PI_MODEL.split("/")[0]
    attempts = events_log_path.parent / "attempts"
    attempts.mkdir(parents=True, exist_ok=True)
    out_json_path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, max_attempts + 1):
        with tempfile.TemporaryDirectory(dir=root) as tmp, tempfile.TemporaryDirectory(dir=root) as clean:
            sb, agent = Path(tmp), Path(clean)
            for key, src in mount_map.items():
                if Path(key).name != key or src.is_symlink():
                    raise PiIsolationError("unsafe mount")
                if src.is_dir():
                    if any(p.is_symlink() for p in src.rglob("*")):
                        raise PiIsolationError("symlink in mount")
                    shutil.copytree(src, sb/key, ignore=shutil.ignore_patterns(*SANDBOX_EXCLUDE_FILES))
                else:
                    shutil.copyfile(src, sb/key)
            for key, value in (inline_files or {}).items():
                if Path(key).name != key or (sb/key).exists():
                    raise PiIsolationError("unsafe inline file")
                (sb/key).write_text(value, encoding="utf-8")
            if list(sb.rglob("*.md")) != [sb/"AGENTS.md"]:
                raise PiIsolationError("expected AGENTS.md only")
            shutil.copyfile(sb/"AGENTS.md", agent/"AGENTS.md")
            shutil.copyfile(schema_path, sb/"output_schema.json")
            tools = agent/"bin"
            tools.mkdir()
            for tool in ("rg", "fd"):
                src = shutil.which(tool) or home/"bin"/tool
                shutil.copy(src, tools/tool)
            env = {"HOME": clean, "TMPDIR": clean, "PI_OFFLINE": "1", "LANG": "en_US.UTF-8",
                   "PATH": os.pathsep.join([str(tools), str(Path(node).parent), "/usr/bin", "/bin"])}
            cmd = [binary, "--mode", "json", "--no-approve", "--no-session", "--no-mcp",
                   "--no-extensions", "--no-skills", "--no-prompt-templates", "--tools", "read,grep,find,ls",
                   "--agent-dir", clean, "--model", PI_MODEL, "--thinking", "xhigh", CODEX_EXEC_TRIGGER]
            if sys.platform == "darwin":
                if not Path("/usr/bin/sandbox-exec").exists():
                    raise PiIsolationError("sandbox-exec unavailable")
                profile = seatbelt_profile(sb, agent, [Path(p).resolve() for p in (binary, node)], case_dir, out_dir)
                cmd = ["/usr/bin/sandbox-exec", "-p", profile, *cmd]
            target = agent/"auth.json"
            log_path = attempts / f"{events_log_path.stem}.{attempt}.jsonl"
            started = datetime.now(timezone.utc)
            with PI_AUTH_LOCK:
                original = read_json(auth).get(provider)
            if not original:
                raise PermissionError("Pi authentication missing")
            try:
                with os.fdopen(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as handle:
                    json.dump({provider: original}, handle)
                with tempfile.TemporaryFile(mode="w+") as err, log_path.open("w", encoding="utf-8") as log:
                    with subprocess.Popen(cmd, cwd=sb, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                          stderr=err, text=True, start_new_session=True) as proc:
                        timer = threading.Timer(timeout_sec, os.killpg, args=(proc.pid, signal.SIGKILL))
                        timer.start()
                        try:
                            _, data = parse_pi_events(proc.stdout, sb=sb, log=log,
                                                      secrets_to_hide=[original.get(k) for k in ("access", "refresh")])
                            if proc.wait():
                                raise ValueError("Pi nonzero exit")
                        except Exception:
                            if proc.poll() is None:
                                os.killpg(proc.pid, signal.SIGKILL)
                            err.seek(0)
                            pi_error(err.read())
                            raise
                        finally:
                            timer.cancel()
                data = scrub_pi_result(data, _ACTIVE_TENDER_ALLOW_BLOB, log_path)
                check_schema(data, schema_path)
                if validator:
                    validator(data)
                end = datetime.now(timezone.utc)
                with log_path.open("a", encoding="utf-8") as log:
                    print(json.dumps(dict(type="bidbench.telemetry", attempt=attempt,
                         started_at_utc=started.isoformat(), finished_at_utc=end.isoformat(),
                         elapsed_sec=round((end-started).total_seconds(), 2))), file=log)
                shutil.copyfile(log_path, events_log_path)
                write_json(out_json_path, data)
                return data
            except (ValueError, KeyError) as exc:
                print(f"[Pi] {events_log_path.name} attempt {attempt}/{max_attempts}: {exc}", flush=True)
                if attempt == max_attempts:
                    raise
                if "transient rate limit" in str(exc):
                    time.sleep(15 * attempt)
            finally:
                try:
                    if target.is_file():
                        sync_pi_auth(auth, provider, read_json(target).get(provider))
                finally:
                    if target.is_file():
                        with target.open("r+b") as handle:
                            handle.write(bytes(target.stat().st_size))
                        target.unlink()


def run_isolated_codex(
    *,
    codex_bin: str,
    model: str,
    reasoning_effort: str,
    service_tier: str | None = None,
    mount_map: dict[str, Path],
    inline_files: dict[str, str] | None = None,
    schema_path: Path,
    out_json_path: Path,
    events_log_path: Path,
    validator: Callable[[dict[str, Any]], None] | None = None,
    timeout_sec: int = DEFAULT_CODEX_TIMEOUT_SEC,
    max_attempts: int = 6,
) -> dict[str, Any]:
    global _RATE_LIMIT_COOLDOWN_UNTIL
    out_json_path.parent.mkdir(parents=True, exist_ok=True)
    events_log_path.parent.mkdir(parents=True, exist_ok=True)
    attempts_dir = events_log_path.parent / "attempts"
    attempts_dir.mkdir(parents=True, exist_ok=True)
    clean_env = {k: v for k, v in os.environ.items() if k in ENV_WHITELIST}
    clean_env.setdefault("LANG", "en_US.UTF-8")
    backoff = (20, 60, 150, 300, 600)
    val_fails = 0
    last_err: Exception | None = None
    stem = events_log_path.name.removesuffix(".events.jsonl")

    for attempt in range(1, max_attempts + 1):
        with _RATE_LIMIT_LOCK:
            wait_g = _RATE_LIMIT_COOLDOWN_UNTIL - time.time()
        if wait_g > 0:
            time.sleep(min(wait_g, 600.0))

        t_start = datetime.now(timezone.utc).isoformat()
        t0_mono = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="bb_sandbox_") as tmp_root:
            sb = Path(tmp_root)
            for rel_dst, src_p in mount_map.items():
                copy_or_hardlink_tree(src_p, sb / rel_dst, exclude_names=SANDBOX_EXCLUDE_FILES)
            for rel_dst, content in (inline_files or {}).items():
                fp = sb / rel_dst
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(content, encoding="utf-8")
                try:
                    os.chmod(fp, 0o444)
                except OSError:
                    pass

            md_in_sb = sorted(p.relative_to(sb).as_posix() for p in sb.rglob("*.md"))
            if md_in_sb != ["AGENTS.md"]:
                raise RuntimeError(f"沙盒内仅允许唯一 AGENTS.md，实际发现: {md_in_sb}")

            tmp_out, tmp_evt, tmp_err = sb / "_out.json", sb / "_events.jsonl", sb / "_stderr.log"
            cmd = [
                codex_bin, "exec", "--ephemeral", "--ignore-user-config", "--ignore-rules",
                "--skip-git-repo-check", "-s", "read-only", "-c", 'approval_policy="never"',
                "-m", model, "-c", f'model_reasoning_effort="{reasoning_effort}"',
            ]
            if service_tier:
                cmd += ["-c", f'service_tier="{service_tier}"']
            cmd += [
                "--json", "--output-schema", str(schema_path.resolve()),
                "-o", str(tmp_out), "-C", str(sb), "-",
            ]
            try:
                with tmp_evt.open("w", encoding="utf-8") as lf, tmp_err.open("w", encoding="utf-8") as ef:
                    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=lf, stderr=ef, text=True, env=clean_env, start_new_session=True)
                    try:
                        proc.communicate(input=CODEX_EXEC_TRIGGER, timeout=timeout_sec)
                    except subprocess.TimeoutExpired as te:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except Exception:
                            proc.kill()
                        proc.wait(timeout=10)
                        raise RuntimeError(f"Codex 会话超时 ({timeout_sec}s): {events_log_path.name}") from te

                if tmp_evt.exists():
                    shutil.copy2(tmp_evt, attempts_dir / f"{stem}.attempt{attempt}.events.jsonl")

                if proc.returncode != 0 or not tmp_out.exists():
                    err_txt = (_extract_jsonl_error_tail(tmp_evt) + "\n" + (tmp_err.read_text(encoding="utf-8", errors="ignore") if tmp_err.exists() else "")).strip()[-2000:]
                    low = err_txt.lower()
                    if any(k in low for k in ("hit your usage limit", "purchase more credits", "insufficient_quota", "exceeded your current quota")):
                        raise QuotaExhaustedError(f"[配额耗尽熔断] {events_log_path.name}: {err_txt}")
                    if any(k in low for k in ("invalid_json_schema", "invalid schema for response_format")):
                        raise NonRetryableSchemaError(f"[Schema 语法被拒绝] {schema_path.name}: {err_txt}")
                    raise RuntimeError(f"Codex 执行失败 (rc={proc.returncode}): {err_txt}")

                raw_out = tmp_out.read_text(encoding="utf-8").strip()
                parsed = json.loads(raw_out)
                check_schema(parsed, schema_path)
                brand_pats, _, brand_repl = load_brand_redactor(REDACTION_JSON)
                evt_hits, out_hits = [], []
                if not events_log_path.name.startswith("stage1_"):
                    evt_hits = _find_non_tender_brand_hits(tmp_evt.read_text(encoding="utf-8", errors="ignore"), brand_pats, _ACTIVE_TENDER_ALLOW_BLOB)
                    out_hits = _find_non_tender_brand_hits(raw_out, brand_pats, _ACTIVE_TENDER_ALLOW_BLOB)
                    if out_hits:
                        parsed = _scrub_obj_brands(parsed, brand_pats, brand_repl, _ACTIVE_TENDER_ALLOW_BLOB)
                if validator is not None:
                    try:
                        validator(parsed)
                    except Exception:
                        (attempts_dir / f"{stem}.attempt{attempt}.rejected.json").write_text(raw_out, encoding="utf-8")
                        raise

                with _VISION_ALERTS_LOCK:
                    if evt_hits:
                        _VISION_BRAND_ALERTS.append({"log_file": events_log_path.name, "source": "raw_events_jsonl", "matched_terms": sorted(set(evt_hits))})
                    if out_hits:
                        _VISION_BRAND_ALERTS.append({"log_file": events_log_path.name, "source": "stage_output_json", "matched_terms": sorted(set(out_hits))})

                meta_line = json.dumps({
                    "type": "bidbench.telemetry",
                    "attempt": attempt,
                    "started_at_utc": t_start,
                    "finished_at_utc": datetime.now(timezone.utc).isoformat(),
                    "elapsed_sec": round(time.monotonic() - t0_mono, 2),
                }, ensure_ascii=False)
                shutil.copy2(tmp_evt, events_log_path)
                with events_log_path.open("a", encoding="utf-8") as af:
                    af.write("\n" + meta_line + "\n")
                out_json_path.write_text(json.dumps(parsed, ensure_ascii=False, indent=2), encoding="utf-8")
                return parsed
            except Exception as exc:
                last_err = exc
                if tmp_evt.exists():
                    shutil.copy2(tmp_evt, events_log_path)
                if isinstance(exc, (QuotaExhaustedError, NonRetryableSchemaError)):
                    break
                if isinstance(exc, ValueError):
                    val_fails += 1
                    if val_fails >= 3 or attempt >= max_attempts:
                        break
                    wait_s = round(4.0 + random.uniform(0.5, 2.0), 1)
                else:
                    if attempt >= max_attempts:
                        break
                    wait_s = round(backoff[min(attempt - 1, len(backoff) - 1)] + random.uniform(1.0, 5.0), 1)
                    if any(k in str(exc).lower() for k in ("429", "rate limit", "too many requests")):
                        with _RATE_LIMIT_LOCK:
                            _RATE_LIMIT_COOLDOWN_UNTIL = max(_RATE_LIMIT_COOLDOWN_UNTIL, time.time() + wait_s)
                print(f"    [WARN] {events_log_path.name} 第 {attempt}/{max_attempts} 次重试 ({wait_s}s): {exc}", flush=True)
                time.sleep(wait_s)
    assert last_err is not None
    raise last_err


# =============================================================================
# 纯数学校验与统计（零业务判断、零静默改分）
# =============================================================================

def _ensure_normalized_units_for_legacy_rubric(item: dict[str, Any]) -> list[dict[str, Any]]:
    """兼容读取无 units 字段的历史锁定表（整体项视作单一连续区间 [0, max_score] 单位）。"""
    if "units" in item and item["units"] is not None:
        return item["units"]
    mx = float(item["max_score"])
    return [{
        "unit_id": f"{item['item_id']}.1",
        "unit_name": item["item_name"],
        "max_score": mx,
        "allowed_scores": None,
        "score_range": {"min": 0.0, "max": mx, "step": None},
    }]


def build_unit_catalog(locked_rubric: dict[str, Any]) -> tuple[list[str], dict[str, dict[str, Any]], dict[str, str]]:
    """从锁定评分表提取有序 unit_ids、unit 元数据映射及 unit_id -> item_id 归属。"""
    unit_ids: list[str] = []
    unit_meta: dict[str, dict[str, Any]] = {}
    unit_to_item: dict[str, str] = {}
    for it in locked_rubric.get("included_items", []):
        iid = it["item_id"]
        is_obj = bool(it.get("is_objective", False))
        for u in _ensure_normalized_units_for_legacy_rubric(it):
            uid = u["unit_id"]
            unit_ids.append(uid)
            unit_meta[uid] = {**u, "item_id": iid, "is_objective": is_obj}
            unit_to_item[uid] = iid
    return unit_ids, unit_meta, unit_to_item


def validate_rubric_arithmetic(rubric: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    if not rubric.get("material_sufficient_for_scoring", True):
        return issues
    inc = rubric.get("included_items", [])
    if not inc:
        issues.append("included_items 为空")
    if float(rubric.get("min_nonzero_tier_step") or 0.0) < 0:
        issues.append("min_nonzero_tier_step 不能为负数")
    seen_i, seen_u, seen_d = set(), set(), set()
    w_sum = Decimal("0")
    for it in inc:
        iid = it["item_id"]
        if iid in seen_i:
            issues.append(f"重复评分项 ID: {iid}")
        seen_i.add(iid)
        mx = _dec(it["max_score"])
        w = _dec(it.get("item_weight", 1.0))
        if mx <= 0 or w <= 0:
            issues.append(f"{iid} 分值或权重必须 > 0")
        if rubric["aggregation_rule"] == "direct_sum" and abs(w - Decimal("1")) > Decimal("0.000001"):
            issues.append(f"direct_sum 模式下 {iid} 的 item_weight 必须为 1.0")
        w_sum += mx * (Decimal("1") if rubric["aggregation_rule"] == "direct_sum" else w)

        if "units" in it:
            units = it.get("units") or []
            if not units:
                issues.append(f"{iid} 的 units 不能为空")
            u_max_sum = Decimal("0")
            for u in units:
                uid = str(u.get("unit_id") or "").strip()
                if not uid or uid in seen_u:
                    issues.append(f"{iid} 存在空或重复 unit_id: {uid}")
                seen_u.add(uid)
                umx = _dec(u.get("max_score", 0))
                if umx <= 0:
                    issues.append(f"{uid} 的 max_score 必须 > 0")
                u_max_sum += umx
                allowed = u.get("allowed_scores")
                srange = u.get("score_range")
                if (allowed is None) == (srange is None):
                    issues.append(f"{uid} 必须且仅能指定 allowed_scores 或 score_range 之一")
                elif allowed is not None:
                    if not allowed:
                        issues.append(f"{uid} 的 allowed_scores 不能为空数组")
                    else:
                        dvals = [_dec(v) for v in allowed]
                        if min(dvals) < 0 or max(dvals) > umx + Decimal("0.0001"):
                            issues.append(f"{uid} 的 allowed_scores 超出 [0, {umx}]")
                elif srange is not None:
                    rmin, rmax = _dec(srange["min"]), _dec(srange["max"])
                    if rmin < 0 or rmin > rmax or rmax > umx + Decimal("0.0001"):
                        issues.append(f"{uid} 的 score_range [{rmin}, {rmax}] 非法")
                    if srange.get("step") is not None and _dec(srange["step"]) <= 0:
                        issues.append(f"{uid} 的 score_range.step 必须 > 0 或为 null")
            if units and u_max_sum + Decimal("0.05") < mx:
                issues.append(f"{iid} 下属 units 满分和 ({u_max_sum}) 小于大项满分 ({mx})")

    for dq in rubric.get("disqualification_rules", []):
        rid = dq["rule_id"]
        if rid in seen_d:
            issues.append(f"重复否决项 ID: {rid}")
        seen_d.add(rid)
    if abs(w_sum - _dec(rubric["scorable_technical_max_score"])) > Decimal("0.05"):
        issues.append(f"加权满分和 ({w_sum:.2f}) != scorable_technical_max_score ({rubric['scorable_technical_max_score']})")
    return issues


def validate_unit_score_value(score: float | int | Decimal, u_meta: dict[str, Any], ctx: str) -> Decimal:
    """严格校验单个计分单位分值合法性，严禁静默截断修分。"""
    d = _dec(score)
    uid = u_meta["unit_id"]
    allowed = u_meta.get("allowed_scores")
    if allowed is not None:
        legal = {_dec(v) for v in allowed}
        if not any(abs(d - lv) <= Decimal("0.0001") for lv in legal):
            raise ValueError(f"[{ctx}] {uid} 非法离散分值 {d}，仅允许 {sorted(float(x) for x in legal)}")
        matched = next(lv for lv in legal if abs(d - lv) <= Decimal("0.0001"))
        return matched
    srange = u_meta.get("score_range") or {"min": 0.0, "max": u_meta["max_score"], "step": None}
    rmin, rmax = _dec(srange["min"]), _dec(srange["max"])
    if d < rmin - Decimal("0.0001") or d > rmax + Decimal("0.0001"):
        raise ValueError(f"[{ctx}] {uid} 分值 {d} 超出合法区间 [{rmin}, {rmax}]")
    step = srange.get("step")
    if step is not None and _dec(step) > 0:
        st = _dec(step)
        rem = (d - rmin) % st
        if min(rem, abs(st - rem)) > Decimal("0.0001"):
            raise ValueError(f"[{ctx}] {uid} 分值 {d} 不符合步长 {st}")
    return d


def validate_evaluation_bijection(eval_obj: dict[str, Any], locked_rubric: dict[str, Any], ctx: str) -> None:
    """校验合成后的大项级 stage3_final 结构双射与合法边界（绝不静默夹逼越界值）。"""
    expected_items = {it["item_id"]: it for it in locked_rubric["included_items"]}
    ikey = "final_item_evaluations" if "final_item_evaluations" in eval_obj else "item_evaluations"
    rows = eval_obj[ikey]
    got_ids = [r["item_id"] for r in rows]
    if len(got_ids) != len(set(got_ids)) or set(got_ids) != set(expected_items.keys()):
        raise ValueError(f"[{ctx}] 评分项不满足 1:1 双射: got={sorted(got_ids)} expected={sorted(expected_items.keys())}")
    by_id = {r["item_id"]: r for r in rows}
    ordered = []
    for it in locked_rubric["included_items"]:
        iid = it["item_id"]
        row = by_id[iid]
        mx = _dec(it["max_score"])
        row["max_score"] = float(mx)
        st = row.get("evaluation_status", "scored")
        if st == "scored":
            if row["score"] is None:
                raise ValueError(f"[{ctx}] {iid} 状态为 scored 但 score 为 null")
            sc = _dec(row["score"])
            if sc < Decimal("-0.0001") or sc > mx + Decimal("0.0001"):
                raise ValueError(f"[{ctx}] {iid} 大项分值 {sc} 超出 [0, {mx}]")
            row["score"] = round_dec_2(sc)
        else:
            row["score"] = None
        ordered.append(row)
    eval_obj[ikey] = ordered

    dkey = "final_disqualification_checks" if "final_disqualification_checks" in eval_obj else (
        "disqualification_checks" if "disqualification_checks" in eval_obj else None
    )
    if dkey is not None:
        all_dq = locked_rubric.get("disqualification_rules", [])
        known_ids = {d["rule_id"] for d in all_dq}
        req_ids = [d["rule_id"] for d in all_dq if d.get("included_in_eval", True)]
        dq_map: dict[str, dict[str, Any]] = {}
        for dr in eval_obj[dkey]:
            rid = dr["rule_id"]
            if rid in dq_map or rid not in known_ids:
                raise ValueError(f"[{ctx}] 重复或非法否决项 ID: {rid}")
            dq_map[rid] = dr
        missing = [rid for rid in req_ids if rid not in dq_map]
        if missing:
            raise ValueError(f"[{ctx}] 漏输出纳入核查的否决项: {missing}")
        eval_obj[dkey] = [dq_map[rid] for rid in req_ids]


def compute_item_weighted_total(item_evals: list[dict[str, Any]], locked_rubric: dict[str, Any]) -> tuple[float, float]:
    rmap = {it["item_id"]: it for it in locked_rubric["included_items"]}
    weighted = locked_rubric["aggregation_rule"] == "weighted_formula"
    earned, eff_max = Decimal("0"), Decimal("0")
    for row in item_evals:
        meta = rmap[row["item_id"]]
        w = _dec(meta.get("item_weight", 1.0)) if weighted else Decimal("1")
        if row.get("evaluation_status") == "unverifiable_page_read_error" and row["score"] is None:
            continue
        earned += _dec(row["score"] or 0.0) * w
        eff_max += _dec(meta["max_score"]) * w
    return round_dec_2(earned), round_dec_2(eff_max)


def compute_symmetric_match_denominator(all_evals_by_aid: dict[str, list[dict[str, Any]]], locked_rubric: dict[str, Any]) -> float:
    tech_max = _dec(locked_rubric.get("scorable_technical_max_score") or 0.0)
    if not all_evals_by_aid:
        return float(tech_max)
    weighted = locked_rubric.get("aggregation_rule") == "weighted_formula"
    common = Decimal("0")
    for it in locked_rubric.get("included_items", []):
        iid = it["item_id"]
        w = _dec(it.get("item_weight", 1.0)) if weighted else Decimal("1")
        all_unr = all(
            (m := next((x for x in evs if x["item_id"] == iid), None)) is not None
            and m.get("evaluation_status") == "unverifiable_page_read_error"
            and m.get("score") is None
            for evs in all_evals_by_aid.values()
        )
        if not all_unr:
            common += _dec(it["max_score"]) * w
    return round_dec_2(common) if common > 0 else float(tech_max)


def compute_disqualification_outcome(dq_checks: list[dict[str, Any]], locked_rubric: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    meta_map = {d["rule_id"]: d for d in locked_rubric.get("disqualification_rules", []) if d.get("included_in_eval", True)}
    triggered, direct_ids = [], []
    accum: dict[tuple[str, int], list[str]] = {}
    for chk in dq_checks:
        rid = chk["rule_id"]
        if rid not in meta_map or chk.get("status") != "triggered":
            continue
        m = meta_map[rid]
        triggered.append({**chk, "consequence_type": m["consequence_type"], "source_clause_and_location": m["source_clause_and_location"], "consequence": m["consequence"]})
        if m["consequence_type"] == "whole_bid_disqualification":
            direct_ids.append(rid)
        elif m["consequence_type"] == "accumulated_threshold_disqualification":
            th = max(1, int(m.get("accumulated_threshold_count") or 1))
            accum.setdefault((str(m.get("source_clause_and_location") or "default"), th), []).append(rid)
    accum_ids = [rid for (_, th), rids in accum.items() if len(rids) >= th for rid in rids]
    return triggered, direct_ids + accum_ids


def find_unverifiable_whole_dq_ids(dq_checks: list[dict[str, Any]], locked_rubric: dict[str, Any]) -> list[str]:
    meta_ids = {d["rule_id"] for d in locked_rubric.get("disqualification_rules", []) if d.get("included_in_eval", True)}
    return [str(c["rule_id"]) for c in dq_checks if c.get("rule_id") in meta_ids and c.get("status") == "unverifiable"]


def resolve_single_unit_score(
    *,
    panel_scores: list[Decimal | None],
    is_objective: bool,
    v_rulings: list[dict[str, Any]],
) -> tuple[Decimal | None, str]:
    """双钥核定与多评委算术合成规则（87号令第55条主观均值 + 第64条客观核定）。"""
    valid_panel = [s for s in panel_scores if s is not None]
    if not valid_panel:
        return None, "unverifiable_page_read_error"
    if not v_rulings and len(set(valid_panel)) == 1:
        return valid_panel[0], "panel_unanimous"

    det_vals = [
        _dec(r["score"])
        for r in v_rulings
        if r is not None and r.get("ruling_type") == "determined" and r.get("score") is not None
    ]
    if len(v_rulings) >= 2 and len(det_vals) >= 2 and v_rulings[0].get("ruling_type") == "determined" and v_rulings[1].get("ruling_type") == "determined":
        v1_s, v2_s = _dec(v_rulings[0]["score"]), _dec(v_rulings[1]["score"])
        if abs(v1_s - v2_s) <= Decimal("0.0001"):
            return v1_s, "dual_key_verified"

    if is_objective and det_vals:
        counts: dict[Decimal, int] = Counter(det_vals)
        best_val, best_cnt = max(counts.items(), key=lambda kv: (kv[1], kv[0]))
        if best_cnt >= 2:
            return best_val, "objective_tiebreak_verified"
        mean_val = sum(valid_panel) / Decimal(len(valid_panel))
        return mean_val, "objective_panel_mean_unresolved"

    if len(set(valid_panel)) == 1:
        return valid_panel[0], "panel_unanimous"
    mean_val = sum(valid_panel) / Decimal(len(valid_panel))
    return mean_val, "subjective_panel_mean"


def resolve_single_rule_status(
    *,
    compliance_statuses: list[str],
    v_rulings: list[dict[str, Any]],
) -> tuple[str, str]:
    """否决规则双钥确认规则：红牌必须经至少 2 名知情核验员一致确认 triggered。"""
    if set(compliance_statuses) == {"not_triggered"} and not v_rulings:
        return "not_triggered", "compliance_unanimous_pass"
    votes = [str(r.get("status") or "") for r in v_rulings if r is not None]
    if votes.count("triggered") >= 2:
        return "triggered", "dual_key_confirmed_red_card"
    if votes.count("not_triggered") >= 2:
        return "not_triggered", "dual_key_cleared"
    return "unverifiable", "unconfirmed_doubt"


def compute_panel_se_and_rank_intervals(
    *,
    exact_pct_by_aid: dict[str, Decimal],
    scorer_raw_pcts_by_aid: dict[str, list[float]],
    compliance_status_by_aid: dict[str, str],
    z_threshold: float = 2.0,
) -> tuple[float, dict[str, dict[str, Any]]]:
    """计算合并卷内标准差 s_w、精确竞争名次、2*SE 可区分名次区间 [rank_lo, rank_hi] 与有效标序位。"""
    num_ss, df_sum = 0.0, 0
    for pts in scorer_raw_pcts_by_aid.values():
        m = len(pts)
        if m >= 2:
            mu = sum(pts) / m
            num_ss += sum((x - mu) ** 2 for x in pts)
            df_sum += (m - 1)
    s_w = math.sqrt(num_ss / df_sum) if df_sum > 0 else 0.0

    # 标准竞争名次（精确百分制分值，仅当精确分值完全相等时才同分并列）
    ordered_aids = sorted(exact_pct_by_aid.keys(), key=lambda a: (-exact_pct_by_aid[a], a))
    ranks: dict[str, int] = {}
    pos = 1
    i = 0
    while i < len(ordered_aids):
        j = i + 1
        while j < len(ordered_aids) and abs(exact_pct_by_aid[ordered_aids[j]] - exact_pct_by_aid[ordered_aids[i]]) <= Decimal("0.0001"):
            j += 1
        for k in range(i, j):
            ranks[ordered_aids[k]] = pos
        pos += (j - i)
        i = j

    # 有效标序位（仅在 compliance_status == "passed" 的标书中排序）
    passed_aids = [a for a in ordered_aids if compliance_status_by_aid.get(a) == "passed"]
    valid_ranks: dict[str, int | None] = {a: None for a in ordered_aids}
    vpos = 1
    vi = 0
    while vi < len(passed_aids):
        vj = vi + 1
        while vj < len(passed_aids) and abs(exact_pct_by_aid[passed_aids[vj]] - exact_pct_by_aid[passed_aids[vi]]) <= Decimal("0.0001"):
            vj += 1
        for vk in range(vi, vj):
            valid_ranks[passed_aids[vk]] = vpos
        vpos += (vj - vi)
        vi = vj

    n_total = len(ordered_aids)
    stats: dict[str, dict[str, Any]] = {}
    for a in ordered_aids:
        n_a = max(1, len(scorer_raw_pcts_by_aid.get(a) or []))
        se_a = s_w / math.sqrt(n_a)
        higher_cnt, lower_cnt = 0, 0
        undecided_peers: list[str] = []
        for b in ordered_aids:
            if b == a:
                continue
            n_b = max(1, len(scorer_raw_pcts_by_aid.get(b) or []))
            se_diff = s_w * math.sqrt(1.0 / n_a + 1.0 / n_b)
            diff_ab = float(exact_pct_by_aid[a] - exact_pct_by_aid[b])
            margin = z_threshold * se_diff
            if se_diff == 0.0:
                if diff_ab < -1e-6:
                    higher_cnt += 1
                elif diff_ab > 1e-6:
                    lower_cnt += 1
                else:
                    undecided_peers.append(f"{b}（同分）")
            else:
                if -diff_ab >= margin:
                    higher_cnt += 1
                elif diff_ab >= margin:
                    lower_cnt += 1
                else:
                    undecided_peers.append(f"{b}（分差 {abs(diff_ab):.1f} < {margin:.1f}）")
        rk_lo = 1 + higher_cnt
        rk_hi = n_total - lower_cnt
        stats[a] = {
            "rank": ranks[a],
            "rank_lo": rk_lo,
            "rank_hi": rk_hi,
            "se_100": round(se_a, 2),
            "valid_rank": valid_ranks[a],
            "undecided_with": undecided_peers,
            "rank_status": "名次稳定" if rk_lo == rk_hi else f"名次区间 {rk_lo}–{rk_hi}（±{round(se_a, 2):.2f}）",
        }
    return round(s_w, 3), stats


def render_locked_rubric_md(rubric: dict[str, Any]) -> str:
    esc = lambda s: str(s or "").replace("|", "\\|").replace("\n", "<br/>")
    lines = [
        f"# 本场锁定评分表：{rubric['project_title']}",
        "",
        f"- **采购人**：{rubric['purchasing_unit']}",
        f"- **评标办法**：{rubric['scoring_method_name']}（原总分 `{rubric['raw_total_score_in_tender']}`，**可评技术满分 `{rubric['scorable_technical_max_score']}`**，最小档差 `{rubric['min_nonzero_tier_step']}`）",
        f"- **汇总方式**：`{rubric['aggregation_rule']}` — {rubric['aggregation_formula_description']}",
        "",
        "## 一、纳入本场计分的评分项",
        "",
        "| 编号 | 评分项 | 属性 | 原条款及位置 | 满分 | 模式/权重 | 计分单位 (`units`) | 各档条件与本场判档说明 |",
        "| :--- | :--- | :---: | :--- | :---: | :--- | :--- | :--- |",
    ]
    for it in rubric["included_items"]:
        ts = "<br/>".join(f"**{esc(t['tier_label'])}（{esc(t['score_rule'])}）**：{esc(t['condition'])}" for t in it["tiers"])
        units = _ensure_normalized_units_for_legacy_rubric(it)
        u_desc = "<br/>".join(
            f"`{esc(u['unit_id'])}` {esc(u['unit_name'])}: "
            + (f"{u['allowed_scores']}" if u.get("allowed_scores") is not None else f"[{u['score_range']['min']}, {u['score_range']['max']}]")
            for u in units
        )
        obj_lbl = "客观" if it.get("is_objective") else "主观"
        lines.append(
            f"| `{esc(it['item_id'])}` | {esc(it['item_name'])} | {obj_lbl} | {esc(it['source_clause_and_location'])} | "
            f"**{it['max_score']}** | {esc(it['scoring_mode'])} / ×{it.get('item_weight', 1.0)}（{esc(it['weight_or_calculation'])}） | "
            f"{u_desc} | {ts}<br/>**【本场判档说明】**：{esc(it['anchoring_guide_and_required_evidence'])} |"
        )
    lines.extend(["", "## 二、不纳入本场计分的条款", "", "| 评分项 | 原条款及位置 | 满分 | 排除原因 |", "| :--- | :--- | :---: | :--- |"])
    for ex in rubric["excluded_items"]:
        lines.append(f"| {esc(ex['item_name'])} | {esc(ex['source_clause_and_location'])} | {ex['max_score']} | {esc(ex['exclusion_reason'])} |")
    lines.extend(["", "## 三、技术否决条款表", "", "| 编号 | 本场核查 | 后果类型 | 原条款及位置 | 触发条件 | 原办法后果 |", "| :--- | :---: | :--- | :--- | :--- | :--- |"])
    for dq in rubric["disqualification_rules"]:
        inc = "纳入" if dq.get("included_in_eval", True) else "不纳入"
        ct = dq["consequence_type"] + (f" (>={dq['accumulated_threshold_count']})" if dq.get("accumulated_threshold_count") else "")
        lines.append(f"| `{esc(dq['rule_id'])}` | {inc} | `{esc(ct)}` | {esc(dq['source_clause_and_location'])} | {esc(dq['trigger_condition'])} | {esc(dq['consequence'])} |")
    return "\n".join(lines) + "\n"


def lock_case_rubric_symmetric(
    *,
    codex_bin: str,
    model: str,
    reasoning_effort: str,
    service_tier: str | None = None,
    tender_prep_dir: Path,
    artifacts_dir: Path,
    logs_dir: Path,
    resume: bool = True,
    extract_b_backend: str = "codex",
) -> dict[str, Any]:
    s1a_p, s1b_p = artifacts_dir / "stage1a_rubric_draft.json", artifacts_dir / "stage1b_rubric_draft.json"
    s1_json, s1_md = artifacts_dir / "stage1_locked_rubric.json", artifacts_dir / "stage1_locked_rubric.md"
    if resume and s1_json.exists():
        locked = json.loads(s1_json.read_text(encoding="utf-8"))
        if not validate_rubric_arithmetic(locked):
            return locked

    def _valid(pl: dict[str, Any]) -> None:
        if errs := validate_rubric_arithmetic(pl):
            raise ValueError("; ".join(errs))

    def _draft(tag: str, out_p: Path, backend: str = "codex") -> dict[str, Any]:
        if resume and out_p.exists():
            d = json.loads(out_p.read_text(encoding="utf-8"))
            _valid(d)
            return d
        log_p = logs_dir / f"stage1_extract_{tag}.events.jsonl"
        if backend == "agy-neon":
            return run_isolated_agy(
                mount_map={"AGENTS.md": AGENTS_DIR / "rubric_extractor.md", "tender": tender_prep_dir},
                schema_path=SCHEMAS_DIR / "rubric.schema.json",
                out_json_path=out_p, events_log_path=log_p,
                validator=_valid, timeout_sec=1800,
            )
        return run_isolated_codex(
            codex_bin=codex_bin, model=model, reasoning_effort=reasoning_effort, service_tier=service_tier,
            mount_map={"AGENTS.md": AGENTS_DIR / "rubric_extractor.md", "tender": tender_prep_dir},
            schema_path=SCHEMAS_DIR / "rubric.schema.json",
            out_json_path=out_p, events_log_path=log_p,
            validator=_valid, timeout_sec=1800,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        fa, fb = pool.submit(_draft, "1A", s1a_p, "codex"), pool.submit(_draft, "1B", s1b_p, extract_b_backend)
        da, db = fa.result(), fb.result()

    rng = secrets.SystemRandom()
    arb_payload = {"草案甲": da, "草案乙": db} if rng.random() >= 0.5 else {"草案甲": db, "草案乙": da}
    locked = run_isolated_codex(
        codex_bin=codex_bin, model=model, reasoning_effort=reasoning_effort, service_tier=service_tier,
        mount_map={"AGENTS.md": AGENTS_DIR / "rubric_arbitrator.md", "tender": tender_prep_dir},
        inline_files={"drafts_to_arbitrate.json": json.dumps(arb_payload, ensure_ascii=False, indent=2)},
        schema_path=SCHEMAS_DIR / "rubric.schema.json",
        out_json_path=s1_json, events_log_path=logs_dir / "stage1_arbitrate_1C.events.jsonl",
        validator=_valid, timeout_sec=1800,
    )
    if errs := validate_rubric_arithmetic(locked):
        raise RuntimeError(f"锁定评分表未通过算术守恒校验: {errs}")
    s1_json.write_text(json.dumps(locked, ensure_ascii=False, indent=2), encoding="utf-8")
    s1_md.write_text(render_locked_rubric_md(locked), encoding="utf-8")
    return locked


# =============================================================================
# 报告渲染（纯数据汇总 · 加固版双轨同表）
# =============================================================================

def build_markdown_report(
    *,
    locked_rubric: dict[str, Any],
    computed_totals: dict[str, dict[str, Any]],
    stage3_final: dict[str, dict[str, Any]],
    quote_audit: dict[str, dict[str, Any]],
    pooled_sw_100: float | None,
    unblind_map: dict[str, dict[str, Any]] | None,
    failed_entries: list[dict[str, Any]],
    vision_brand_alerts: list[dict[str, Any]],
) -> str:
    esc = lambda s: str(s or "").replace("|", "\\|").replace("\n", "<br/>")
    lbl = lambda aid: f"{aid}（{unblind_map[aid]['display_name']}）" if (unblind_map and aid in unblind_map) else aid
    ordered = [
        x["anon_id"]
        for x in sorted(
            computed_totals.values(),
            key=lambda r: (int(r["rank"]), -float(r["score_rate_pct"]), r["anon_id"]),
        )
    ]
    rk_cnt = Counter(int(ct["rank"]) for ct in computed_totals.values())
    top_aid = ordered[0] if ordered else ""
    top_valid_aid = next((a for a in ordered if computed_totals[a].get("valid_rank") == 1), "")

    headline_lines = []
    if top_aid:
        t_ct = computed_totals[top_aid]
        t_nm = unblind_map[top_aid]["display_name"] if (unblind_map and top_aid in unblind_map) else top_aid
        headline_lines.append(f"- **技术分最高**：{t_nm}（`{t_ct['score_100']:.1f}` 分｜实质符合性：{t_ct['disqualification_summary']}）")
    if top_valid_aid:
        v_ct = computed_totals[top_valid_aid]
        v_nm = unblind_map[top_valid_aid]["display_name"] if (unblind_map and top_valid_aid in unblind_map) else top_valid_aid
        headline_lines.append(f"- **通过者中技术分最高**：{v_nm}（`{v_ct['score_100']:.1f}` 分）")
    else:
        headline_lines.append("- **通过者中技术分最高**：无（本场无全项通过标书）")

    out = [
        f"# BidBench 技术标评审报告 {'【揭盲校准版】' if unblind_map else '【匿名正式版】'}",
        "",
        f"- **招标项目**：{locked_rubric['project_title']}",
        f"- **采购人**：{locked_rubric['purchasing_unit']}",
        f"- **评标引擎版本**：`{PIPELINE_ARCH_VERSION}`（`{PIPELINE_RELEASE_VERSION}`）",
        f"- **跨卷残差标准差 (`s_cross`)**：`{round(pooled_sw_100, 2) if pooled_sw_100 is not None else '不可估'}`（百分制）",
        *headline_lines,
        "",
        "## 一、本场成绩表（技术分主榜 + 实质符合性红牌 + 有效标序位）",
        "",
        f"| 技术名次（可区分区间） | {'产品名称' if unblind_map else '参评编号'} | 技术得分（±SE） | 三评面板轨迹（原表分） | 实质符合性（双钥核定） | 有效标序位 |",
        "| :---: | :--- | :---: | :---: | :--- | :---: |",
    ]
    for aid in ordered:
        ct = computed_totals[aid]
        rk = int(ct["rank"])
        rk_prefix = f"{'并列' if rk_cnt[rk] > 1 else ''}第 {rk} 名"
        rk_txt = f"**{rk_prefix}**（`{ct['rank_lo']}–{ct['rank_hi']}`）"
        nm = f"**{esc(unblind_map[aid]['display_name'])}**" if unblind_map else f"**{aid}**"
        vr = f"**{ct['valid_rank']}**" if ct.get("valid_rank") is not None else "—"
        traj = " / ".join(f"{x:.2f}" if x is not None else "—" for x in ct.get("panel_raw_totals", []))
        out.append(
            f"| {rk_txt} | {nm} | **{ct['score_100']:.1f}**（±{round(ct['se_100'], 2) if ct['se_100'] is not None else '不可估'}） | `{traj}` | "
            f"**{esc(ct['disqualification_summary'])}** | {vr} |"
        )
    for fe in failed_entries:
        fnm = f"**{esc(fe['display_name'])}**" if unblind_map else f"**{esc(fe['failed_code'])}**"
        if fe.get("has_formal_score", True):
            out.append(f"| **第 {fe['rank']} 名** | {fnm} | **0.0** | — | **无有效文稿** | — |")
        else:
            out.append(f"| **无分单列** | {fnm} | **{esc(fe.get('no_score_label') or '无分单列')}** | — | **未参评/无分单列** | — |")

    out.extend(["", "## 二、逐项计分表", "", render_locked_rubric_md(locked_rubric)])
    for aid in ordered:
        ct = computed_totals[aid]
        out.extend([
            f"### {lbl(aid)}（折算 `{ct['score_100']:.1f}` / 100；原表 `{ct['technical_score']:.2f} / {ct['technical_max_score']:.2f}`；引文命中 `{quote_audit[aid]['verified_quotes']}/{quote_audit[aid]['checked_quotes']} = {quote_audit[aid]['hit_rate_pct']:.1f}%`）",
            "",
            "| 评分项 | 定值来源与档位 | 得分 | 招标依据 | 标书原文及页码 | 判档与核定理由 |",
            "| :--- | :---: | :---: | :--- | :--- | :--- |",
        ])
        for it in stage3_final[aid]["final_item_evaluations"]:
            evs = "<br/>".join(
                f"{'[扣分反证] ' if q.get('quote_role') == 'counter' else ''}「{esc(q['verbatim_quote'])}」*（{esc(q['location'])}）*"
                for q in it["evidence_quotes"]
            ) or "无直接原文引文"
            sc = "无法核验" if it["score"] is None else f"**{it['score']:.2f}**"
            out.append(
                f"| **{esc(it['item_id'])} {esc(it['item_name'])}**（{it['max_score']}） | {esc(it['tier_applied'])} | "
                f"{sc} | {esc(it['tender_basis_and_location'])} | {evs} | {esc(it['reasoning'])}<br/>*【核查范围】{esc(it['search_scope_note'])}* |"
            )
        out.append("")

    out.extend(["## 三、跨卷双钥核定与实质符合性详情", ""])
    for aid in ordered:
        for notice in computed_totals[aid]["subthreshold_accumulated_notices"]:
            out.append(f"- **[累计未达阈值] {lbl(aid)} · `{notice['rule_id']}`** {esc(notice['explanation'])}")
        for dq in computed_totals[aid]["triggered_disqualifications"]:
            out.append(
                f"- **[双钥确认红牌] {lbl(aid)} · `{dq['rule_id']}`**：{dq['source_clause_and_location']}｜"
                f"「{dq['evidence_quote']}」（{dq['location']}）｜{dq['explanation']}"
            )
    for va in vision_brand_alerts:
        out.append(f"- **[原图品牌特征告警]** `{va['log_file']}`（`{va['source']}`）")
    return "\n".join(out) + "\n"


# =============================================================================
# 主调度流程（纯工作组织者：双探针 -> 3+3 跨卷评审 -> 封闭核实单 -> 双钥核定）
# =============================================================================

def seat_alias_map(aids):
    n = len(aids)
    first = list(range(n))
    middle = [(n//2 + i * (2 if n % 2 else 1)) % n for i in first]
    orders = [first, middle, first[::-1]] if n > 2 else [first, middle, first]
    return {str(r): {f"CAND-{k:02d}": aids[i] for k, i in enumerate(order, 1)}
            for r, order in enumerate(orders, 1)}


def panel_blocks(rubric, n):
    def chunks(ids, limit):
        size = max(1, limit // n)
        return [ids[i:i+size] for i in range(0, len(ids), size)]
    units = [block for it in rubric["included_items"]
             for block in chunks([u["unit_id"] for u in _ensure_normalized_units_for_legacy_rubric(it)], 20)]
    rules = chunks([r["rule_id"] for r in rubric["disqualification_rules"] if r["included_in_eval"]], 30)
    return units, rules


def evidence_index(root, aids):
    index = {}
    manifests_dir = root.parent / "manifests"
    for aid in [*aids, "tender"]:
        tender = aid == "tender"
        base = root/"tender" if tender else root/"submissions"/aid
        raw = (base/("tender_pages.txt" if tender else "submission_pages.txt")).read_text(encoding="utf-8")
        pages = build_page_corpus_index(raw)
        images = {int(m[1]) for path in (base/"pages").glob("*.jpg")
                  if (m := re.fullmatch(r"(?:doc\d+_)?page_(\d+)\.jpg", path.name))
                  and path.is_file() and not path.is_symlink() and path.stat().st_size}
        if not images and not (base/"pages").exists():
            m_path = (base/"tender_manifest.json") if tender else (manifests_dir/f"{aid}_manifest.json")
            if m_path.is_file():
                m_obj = read_json(m_path)
                if tender:
                    images = {p for d in (m_obj.get("rendered_documents") or []) if d.get("page_prefix")
                              for p in range(1, int(d.get("page_count") or 0) + 1)}
                else:
                    cnt = int(m_obj.get("rendered_page_count") or 0)
                    if cnt > 0:
                        images = set(range(1, cnt + 1))
        index[aid] = (pages, images, normalize_for_quote_match(raw) if tender else "")
    return index


def check_quote(q, aid, index):
    tender = q["source_doc"] == "tender"
    pages, images, corpus = index["tender" if tender else aid]
    page, raw = q["page_number"], q["verbatim_quote"].strip()
    if page < 1 or not raw or (not tender and page not in pages and page not in images):
        raise ValueError(f"invalid physical page {aid} {page}")
    if q["quote_kind"] == "visual_observation":
        if page not in images:
            raise ValueError(f"missing page image {aid} {page}")
        return
    if not tender:
        # Preserve both individual page boundaries and continuous text split by pagination.
        window = [pages.get(i, "") for i in range(page-1, page+2)]
        corpus = "\n".join(window + ["".join(window)])
    # Carry the explicit sign across a line break (e.g. GB55030-\n2022).
    raw = re.sub(r"(?<=[+\-≤≥<>])\s*\n\s*(?=\d)", "", raw)
    terms = [normalize_for_quote_match(t) for t in re.split(r"(?:\.{3,}|…+|\n+)", raw) if t.strip()]
    if not terms or not all(quote_term_matches(t, corpus) for t in terms):
        raise ValueError(f"quote page window mismatch {aid} {page}")


def require_ids(rows, field, ids):
    if sorted(r[field] for r in rows) != sorted(ids):
        raise ValueError(f"{field} bijection mismatch")


def check_probe(data, aid, sheet, index):
    require_ids(data["item_maps"], "item_id", sheet["item_ids"])
    targets = set(sheet["item_ids"] + sheet["unit_ids"] + sheet["rule_ids"])
    pages, images, _ = index[aid]
    for row in data["item_maps"] + data["evidence_pairs"]:
        if "coverage_summary" in row and not row["coverage_summary"].strip():
            raise ValueError("empty coverage summary")
        for span in row["page_spans"] if "page_spans" in row else [row["page_span"]]:
            if len(span) != 2:
                raise ValueError("probe page span length")
            start, end = span
            if start < 1 or start > end or not {start, end} <= pages.keys() | images:
                raise ValueError("probe page span")
    for row in data["evidence_pairs"]:
        if row["target_id"] not in targets or not row["counter_search_scope"].strip():
            raise ValueError("probe target or search scope")
        for q in [row["observation"], *row["counter_quotes"]]:
            check_quote(q, aid, index)


def probe_slots(backends):
    if len(backends) != 2 or not set(backends) <= {"codex", "pi-neon", "agy-neon"}:
        raise ValueError("probe-backends requires exactly two codex, pi-neon or agy-neon slots")
    return {f"p{i}_{name}" if backends[0] == backends[1] else name: name
            for i, name in enumerate(backends, 1)}


def merge_probes(probes):
    result = {}
    for field in ("item_maps", "evidence_pairs"):
        grouped = {}
        for src, data in probes.items():
            for row in data[field]:
                if field == "item_maps":
                    key = (row["item_id"], tuple(map(tuple, row["page_spans"])), normalize_for_quote_match(row["coverage_summary"]))
                else:
                    q = row["observation"]
                    key = (row["target_id"], tuple(row["page_span"]), normalize_for_quote_match(q["verbatim_quote"]))
                group = grouped.setdefault(key, {**row, "sources": [], "variants": []})
                if src not in group["sources"]:
                    group["sources"].append(src)
                if any(group[k] != v for k, v in row.items()):
                    group["variants"].append({"source": src, **row})
        result[field] = list(grouped.values())
    return result


def unpack_panel(data, aliases, units, rules, meta, index):
    decoded = {}
    for field, rows in data.items():
        is_rule = field.startswith("rule")
        key = "rule_id" if is_rule else "unit_id"
        require_ids(rows, key, rules if is_rule else units)
        for row in rows:
            target = row[key]
            if not target.strip() or ("law_basis" in row and not row["law_basis"].strip()):
                raise ValueError("empty target or law basis")
            require_ids(row["candidates"], "candidate_id", aliases)
            for c in row["candidates"]:
                aid = aliases[c["candidate_id"]]
                if not c["explanation" if is_rule else "why"].strip():
                    raise ValueError("empty explanation")
                if not c["counter_search_scope"].strip():
                    raise ValueError("empty search scope")
                for q in c["support_quotes"] + c["counter_quotes"]:
                    check_quote(q, aid, index)
                support = any(q["source_doc"] == "submission" for q in c["support_quotes"])
                if is_rule:
                    if c["status"] == "triggered":
                        if not c["is_missing"] and not support:
                            raise ValueError("red card requires submission evidence")
                        if field == "rule_rulings" and not c["independent_fact_key"].strip():
                            raise ValueError("missing fact key")
                else:
                    if "status" in c and (c["status"] == "determined") != (c["score"] is not None):
                        raise ValueError("determination mismatch")
                    if c["score"] is not None:
                        score = validate_unit_score_value(c["score"], meta[target], aid)
                        missing_zero = c["is_missing"] and score == 0 and _dec(c["score"]) == 0
                        if score != _dec(c["score"]) or not (support or missing_zero):
                            raise ValueError("invalid score or missing support")
                decoded[aid, target] = {**c, **{k: v for k, v in row.items() if k != "candidates"}}
    return decoded


def review_sheet(panel, aids, meta, rules, blocks=None):
    u2b = {u: idx for idx, b in enumerate(blocks) for u in b} if blocks else {}
    needed, shared = set(), {}
    for a in aids:
        by_page = {}
        for uid, u in meta.items():
            votes = panel[a, uid]
            values = {v["score"] for v in votes}
            if (u["allowed_scores"] is not None or u["is_objective"]) and (None in values or len(values) > 1):
                needed.add(uid)
            if u["allowed_scores"] is not None and not u["is_objective"]:
                page_counts = {}
                for v in votes:
                    if v["score"] is not None and v["score"] < u["max_score"]:
                        defect_qs = v.get("counter_quotes") or v["support_quotes"]
                        for pno in {q["page_number"] for q in defect_qs if q["source_doc"] == "submission"}:
                            page_counts[pno] = page_counts.get(pno, 0) + 1
                for pno, cnt in page_counts.items():
                    if cnt >= 2:
                        by_page.setdefault(pno, set()).add(uid)
        shared[a] = [
            {"page_number": p, "unit_ids": sorted(ids)}
            for p, ids in sorted(by_page.items())
            if len(ids) > 1 and (not u2b or len({u2b[x] for x in ids}) > 1)
        ]
        for group in shared[a]:
            needed.update(group["unit_ids"])
    flagged = [rid for rid in rules if any(v["status"] != "not_triggered" for a in aids for v in panel[a, rid])]
    return {"unit_ids": [u for u in meta if u in needed], "rule_ids": flagged, "shared_pages": shared}


def verifier_batches(docket, n):
    def chunks(ids, limit):
        size = max(1, limit // max(1, n))
        return [ids[i:i+size] for i in range(0, len(ids), size)]
    u_chunks = chunks(docket["unit_ids"], 30)
    r_chunks = chunks(docket["rule_ids"], 30)
    if len(u_chunks) <= 1 and len(r_chunks) <= 1 and (u_chunks or r_chunks):
        return [(docket["unit_ids"], docket["rule_ids"])]
    return [(u, []) for u in u_chunks] + [([], r) for r in r_chunks]


def resolve_cross_unit(votes, meta, keys, conflict=False):
    values = sorted(_dec(v["score"]) for v in votes if v["score"] is not None)
    unanimous = len(values) == 3 and values[0] == values[-1]
    discrete = meta["allowed_scores"] is not None
    if conflict or (not unanimous and (discrete or meta["is_objective"])):
        if len(keys) == 2 and all(k["status"] == "determined" for k in keys) and keys[0]["score"] == keys[1]["score"]:
            return validate_unit_score_value(keys[0]["score"], meta, "dual_key"), "dual_key_verified"
    if unanimous:
        return values[0], "cross_panel_unanimous"
    if not values:
        raise ValueError("no recoverable unit score")
    if discrete:
        value, count = Counter(values).most_common(1)[0]
        if count >= 2:
            return value, "discrete_majority_fallback_unresolved"
        return values[(len(values)-1)//2], "discrete_median_unresolved"
    return sum(values)/len(values), "objective_mean_unresolved" if meta["is_objective"] else "cross_panel_mean"


def resolve_cross_rule(rid, votes, keys):
    status, mode, fact = "unverifiable", "dual_key_unresolved", ""
    if not keys:
        if any(v["status"] != "not_triggered" for v in votes):
            raise ValueError("missing dual key")
        status, mode = "not_triggered", "compliance_unanimous_pass"
    elif len(keys) == 2:
        valid = [k["rule_valid_for_whole_bid_dq"] for k in keys]
        states = [k["status"] for k in keys]
        if not any(valid):
            status, mode = "not_triggered", "rule_invalidated_by_tender_law"
        elif states == ["not_triggered"]*2:
            status, mode = "not_triggered", "dual_key_cleared"
        elif all(valid) and states == ["triggered"]*2:
            status, mode, fact = "triggered", "dual_key_confirmed_red_card", rid
    evidence = [
        *(dict(q, quote_role="support") for v in keys or votes for q in v["support_quotes"]),
        *(dict(q, quote_role="counter") for v in keys or votes for q in (v.get("counter_quotes") or [])),
    ]
    return dict(rule_id=rid, status=status, resolution_mode=mode, independent_fact_key=fact,
                verifier_fact_keys=[k["independent_fact_key"].strip() for k in keys] if fact else [],
                evidence_quote="……".join(q["verbatim_quote"] for q in evidence),
                location="、".join(f"{q['source_doc']} 第{q['page_number']}页" for q in evidence) or "全文检索",
                explanation="；".join(v["explanation"] for v in keys or votes), support_quotes=evidence)


def independent_count(rows):
    return min(len({c["verifier_fact_keys"][i] for c in rows}) for i in (0, 1))


def cross_disqualifications(checks, rubric):
    # Canonicalize each verifier's own partition within this submission only.
    confirmed = sorted((c for c in checks if c["status"] == "triggered"), key=lambda c: c["rule_id"])
    for i in (0, 1):
        canonical = {}
        for c in confirmed:
            key = c["verifier_fact_keys"][i]
            if not key:
                raise ValueError("missing fact key")
            c["verifier_fact_keys"][i] = canonical.setdefault(key, c["rule_id"])
    representative = min((0, 1), key=lambda i: len({c["verifier_fact_keys"][i] for c in confirmed}))
    for c in confirmed:
        c["independent_fact_key"] = c["verifier_fact_keys"][representative]
    triggered, _ = compute_disqualification_outcome(checks, rubric)
    groups = {}
    rules = {r["rule_id"]: r for r in rubric["disqualification_rules"]}
    cards, notices = [], []
    for c in triggered:
        r = rules[c["rule_id"]]
        if r["consequence_type"] == "accumulated_threshold_disqualification":
            groups.setdefault((r["source_clause_and_location"], r["accumulated_threshold_count"]), []).append(c)
        else:
            cards.append(c)
    for (_, threshold), rows in groups.items():
        (cards if independent_count(rows) >= (threshold or 1) else notices).extend(rows)
    return cards, notices


def paired_variance(blocks, cap=None):
    """E[(D_r-D_s)^2]/2 for distinct seats. Independent permutations across capped blocks."""
    if cap is None:
        return sum(sum((x-y)**2 for x, y in itertools.combinations([a-b for a, b in block], 2))
                   / (len(block)*(len(block)-1)) for block in blocks)
    # Marginalize two distinct seats per block; grouping equal capped sums avoids enumerating R!^B.
    states = Counter({(0, 0, 0, 0): 1})
    for block in blocks:
        new = Counter()
        for (first, second), count in Counter(itertools.permutations(block, 2)).items():
            for prev, weight in states.items():
                new[tuple(min(cap, x+y) for x, y in zip(prev, first+second))] += count*weight
        states = new
    return Fraction(sum((x-y-u+v)**2*w for (x,y,u,v), w in states.items()), 2*states.total())


def cross_stats(rubric, blocks, panel, exact, passed, denom):
    aids = list(exact)
    n = len(aids)
    ids, meta, parent = build_unit_catalog(rubric)
    r = len(panel[aids[0], ids[0]]) if aids and ids else 0
    ok = n >= 2 and r >= 2 and all(len(panel[a,u]) == r and all(v["score"] is not None for v in panel[a,u])
                                    for a in aids for u in ids)
    variances = {}
    if ok:
        for a, b in itertools.combinations(aids, 2):
            total = Fraction()
            for item in rubric["included_items"]:
                relevant = [block for block in blocks if parent[block[0]] == item["item_id"]]
                cap = Fraction(_dec(item["max_score"]))
                capped = sum(_dec(meta[u]["max_score"]) for block in relevant for u in block) > _dec(item["max_score"])
                pairs = [[tuple(sum(Fraction(_dec(panel[c,u][s]["score"])) for u in block)
                                for c in (a, b)) for s in range(r)] for block in relevant]
                scale = Fraction(_dec(item["item_weight"]))*100/Fraction(denom)
                total += paired_variance(pairs, cap if capped else None)*scale**2
            variances[a,b] = variances[b,a] = total
    # Sum of pairwise sample variances equals N * SS_E / (R-1).
    cross = math.sqrt(sum(variances.values())/(2*n*(n-1))) if ok else None
    shown = {a: round_score_100(exact[a]) for a in aids}
    stats = {}
    for a in aids:
        se = {b: math.sqrt(variances[a,b]/r) if ok else None for b in aids if b != a}
        distinct = [b for b in se if ok and shown[a] != shown[b] and
                    Fraction(exact[a]-exact[b])**2*r >= 4*variances[a,b]]
        lo = 1 + sum(shown[b] > shown[a] for b in distinct)
        hi = n - sum(shown[b] < shown[a] for b in distinct)
        stats[a] = dict(rank=1+sum(x > shown[a] for x in shown.values()), rank_lo=lo, rank_hi=hi,
                        valid_rank=1+sum(shown[b] > shown[a] for b in passed) if a in passed else None,
                        rank_status="名次稳定" if lo == hi else f"名次区间 {lo}–{hi}",
                        undecided_with=[b for b in se if b not in distinct],
                        se_estimable=ok, s_cross_100=cross, se_100=cross/math.sqrt(r) if ok else None, se_delta_100=se)
    return cross, stats


def finalize_panel(rubric, aids, blocks, panel, keys, docket):
    _, meta, parent = build_unit_catalog(rubric)
    rules = [r["rule_id"] for r in rubric["disqualification_rules"] if r["included_in_eval"]]
    denom = _dec(rubric["scorable_technical_max_score"])
    finals, totals, exact, audits = {}, {}, {}, {}
    for aid in aids:
        conflicts = {u for g in docket["shared_pages"][aid] for u in g["unit_ids"]}
        ledger, items = [], []
        earned = Decimal(0)
        raw = [Decimal(0)] * 3
        for item in rubric["included_items"]:
            iid, cap, weight = item["item_id"], _dec(item["max_score"]), _dec(item["item_weight"])
            ids = [u for u in meta if parent[u] == iid]
            reasons, modes, scopes, evidence = [], [], [], []
            subtotal = Decimal(0)
            for uid in ids:
                votes, reviews = panel[aid, uid], keys.get((aid, uid), [])
                val, mode = resolve_cross_unit(votes, meta[uid], reviews, uid in conflicts)
                subtotal += val
                modes.append(mode)
                ledger.append(dict(unit_id=uid, resolution_mode=mode, score=float(val), exact_score=str(val),
                                   panel_scores=[v["score"] for v in votes]))
                sources = reviews if mode == "dual_key_verified" else votes
                for v in sources:
                    reasons.append(uid+" "+v["why"])
                    scopes.append(v["counter_search_scope"])
                    deduction = val < _dec(meta[uid]["max_score"]) and v["score"] is not None and v["score"] < meta[uid]["max_score"]
                    evidence.extend((0 if deduction else 3, dict(q, quote_role="counter")) for q in (v.get("counter_quotes") or []))
                    evidence.extend((1 if deduction else 2, dict(q, quote_role="support")) for q in v["support_quotes"])
            for r in range(3):
                vals = [panel[aid,u][r]["score"] for u in ids]
                if None in vals:
                    raw[r] = None
                elif raw[r] is not None:
                    raw[r] += min(cap, sum(map(_dec, vals)))*weight
            earned += min(cap, subtotal)*weight
            items.append(dict(item_id=iid, item_name=item["item_name"], max_score=float(cap),
                              score=round_dec_2(min(cap, subtotal)), evaluation_status="scored",
                              tier_applied=" / ".join(dict.fromkeys(modes)), reasoning="；".join(reasons),
                              tender_basis_and_location=item["source_clause_and_location"],
                              search_scope_note="；".join(dict.fromkeys(scopes)),
                              evidence_quotes=[dict(q, location=f"{q['source_doc']} 第{q['page_number']}页")
                                               for _, q in sorted(evidence, key=lambda e:e[0])]))
        checks = [resolve_cross_rule(r, panel[aid,r], keys.get((aid,r), [])) for r in rules]
        cards, notices = cross_disqualifications(checks, rubric)
        doubts = find_unverifiable_whole_dq_ids(checks, rubric)
        trajectory = [round_dec_2(x) if x is not None else None for x in raw]
        finals[aid] = dict(anon_id=aid, pipeline_architecture=PIPELINE_ARCH_VERSION, release_version=PIPELINE_RELEASE_VERSION,
                           unit_resolutions=ledger,
                           panel_raw_totals=trajectory, final_item_evaluations=items, final_disqualification_checks=checks,
                           subthreshold_accumulated_notices=notices)
        validate_evaluation_bijection(finals[aid], rubric, aid)
        count = sum(len(it["evidence_quotes"]) for it in items) + sum(len(c["support_quotes"]) for c in checks)
        audits[aid] = dict(checked_quotes=count, verified_quotes=count, hit_rate_pct=100.0, unmatched_samples=[])
        exact[aid] = earned*100/denom
        status = "red_card" if cards else ("doubt" if doubts else "passed")
        badge = "红牌 " + "、".join(c["rule_id"] for c in cards) if cards else ("存疑 "+"、".join(doubts) if doubts else "通过")
        totals[aid] = dict(anon_id=aid, technical_score=round_dec_2(earned), technical_max_score=float(denom),
                           effective_verified_max_score=float(denom), score_rate_pct=round_dec_2(exact[aid]),
                           score_100=round_score_100(exact[aid]), panel_raw_totals=trajectory,
                           compliance_status=status, substantive_pass=status=="passed", is_disqualified=bool(cards),
                           disqualification_summary=badge, triggered_disqualifications=cards,
                           independent_disqualification_count=independent_count(cards),
                           disqualified_clause_count=len(cards), unverifiable_disqualification_count=len(doubts),
                           subthreshold_accumulated_notices=notices)
    cross, stats = cross_stats(rubric, blocks, panel, exact, [a for a in aids if totals[a]["substantive_pass"]], denom)
    for a in aids:
        totals[a].update(stats[a])
    return finals, totals, audits, cross


def run_pipeline(
    *,
    case_dir: Path,
    out_dir: Path,
    model: str = "gpt-6.3-astra",
    reasoning_effort: str = "max",
    service_tier: str | None = None,
    parallel: int = 3,
    panel_size: int = 3,
    compliance_size: int = 3,
    verifier_size: int = 2,
    split_mode: str = "cross",
    probe_backends: str = "codex,codex",
    z_threshold: float = 2.0,
    resume: bool = True,
    lock_rubric_only: bool = False,
    locked_rubric_path: Path | None = None,
    min_tech_max_gate: float = 0.0,
    seed_blind: str | None = None,
    preflight: bool = False,
) -> dict[str, Any]:
    global _ACTIVE_TENDER_ALLOW_BLOB
    with _VISION_ALERTS_LOCK:
        _VISION_BRAND_ALERTS.clear()

    backends = probe_backends.split(",")
    slots = probe_slots(backends)
    if (panel_size, compliance_size, verifier_size, split_mode, z_threshold) != (3, 3, 2, "cross", 2.0):
        raise ValueError("cross_panel_v4 requires 3/3/2 seats, cross blocks and z=2")
    parallel = max(1, int(parallel))
    panel_cfg = {
        "architecture": PIPELINE_ARCH_VERSION,
        "release_version": PIPELINE_RELEASE_VERSION,
        "panel_size": panel_size,
        "compliance_size": compliance_size,
        "verifier_size": verifier_size,
        "split_mode": split_mode,
        "z_threshold": z_threshold,
    }
    ext_rub = locked_rubric_path or ((case_dir / "locked_rubric_v2.json") if (not lock_rubric_only and (case_dir / "locked_rubric_v2.json").exists()) else None)

    logs_dir, prep_root, manifests_dir, artifacts_dir = out_dir / "logs", out_dir / "prepared_materials", out_dir / "manifests", out_dir / "stage_outputs"
    for d in (out_dir, logs_dir, prep_root, manifests_dir, artifacts_dir):
        d.mkdir(parents=True, exist_ok=True)

    # 防止不同架构版本的产物在 --resume 下混用
    arch_marker = artifacts_dir / "pipeline_version.json"
    lock_path = artifacts_dir/"stage1_locked_rubric.json"
    panel_cfg.update(probe_backends=backends, model=model, reasoning_effort=reasoning_effort,
                     service_tier=service_tier or "default", pi_model=PI_MODEL, pi_thinking="xhigh",
                     agents_sha256=compute_agents_bundle_sha256(), schemas_sha256=compute_schemas_bundle_sha256(),
                     orchestrator_sha256=sha256_file(Path(__file__)),
                     lock_mode="external" if ext_rub else "extracted",
                     locked_rubric_sha256=sha256_file(ext_rub) if ext_rub else None)
    if "agy-neon" in backends:
        panel_cfg["agy_model"] = AGY_MODEL
    if resume:
        if arch_marker.exists():
            if lock_path.exists():
                if not ext_rub:
                    panel_cfg["locked_rubric_sha256"] = sha256_file(lock_path)
                elif sha256_file(lock_path) != panel_cfg["locked_rubric_sha256"]:
                    raise RuntimeError("resume locked rubric hash mismatch")
            if read_json(arch_marker) != panel_cfg:
                raise RuntimeError("resume architecture/backend/model/lock mismatch")
        elif any(artifacts_dir.iterdir()) or any(logs_dir.iterdir()):
            raise RuntimeError("resume missing pipeline_version")
    codex_bin = resolve_codex_bin()
    auth_channel = run_codex_preflight(codex_bin, model, service_tier=service_tier) if preflight else detect_codex_auth_channel(codex_bin)
    write_json(arch_marker, panel_cfg)

    case_cfg = json.loads((case_dir / "case-config.json").read_text(encoding="utf-8"))
    tender_prep = prep_root / "tender"
    if resume and (tender_prep / "tender_manifest.json").exists():
        tender_manifest = json.loads((tender_prep / "tender_manifest.json").read_text(encoding="utf-8"))
    else:
        tender_manifest = prepare_tender_bundle(case_dir / "input", tender_prep)

    contestants: list[dict[str, Any]] = []
    failed_contestants: list[dict[str, Any]] = []
    rng_sys = secrets.SystemRandom()
    blind_key: dict[str, Any] = {}
    anon_entries: list[dict[str, Any]] = []
    anon_ids: list[str] = []
    if not lock_rubric_only:
        sub_lock_map, sub_reason_map = {}, {}
        if (case_dir / "submissions-lock.json").exists():
            for ent in json.loads((case_dir / "submissions-lock.json").read_text(encoding="utf-8")).get("entries", []):
                eid = ent.get("vendor_id") or ent.get("id") or ""
                sub_lock_map[eid] = ent.get("generation_status", "completed")
                if ent.get("failure_reason"):
                    sub_reason_map[eid] = str(ent["failure_reason"])

        for c in (case_cfg.get("contestants") or case_cfg.get("products") or []):
            cid_v = c.get("id") or c.get("vendor_id") or ""
            fn = c.get("submission_file") or ""
            st = c.get("generation_status") or sub_lock_map.get(cid_v) or ("completed" if (fn and (case_dir / "submissions" / fn).is_file()) else "missing")
            norm = {**c, "id": cid_v, "display_name": c.get("display_name") or c.get("name") or cid_v, "generation_status": st}
            if st == "completed":
                contestants.append(norm)
            else:
                rsn = str(c.get("failure_reason") or sub_reason_map.get(cid_v) or f"生成状态为 {st}")
                if cid_v == "xique" and st in {"operator_error", "refused", "access_restricted"}:
                    raise RuntimeError(f"[利益冲突防弃权门禁] xique 严禁使用 '{st}' 免责！")
                if st == "operator_error" and re.search(r"(?:欠费|余额不足|未充值|积分不足|字数不足|未登录|掉线|登录过期|cookie失效)", rsn, re.I):
                    raise RuntimeError(f"[开奖前自检门禁] {cid_v} operator_error 涉及欠费或未登录: {rsn}")
                norm["failure_reason"] = rsn
                failed_contestants.append(norm)
        if not contestants:
            raise RuntimeError("未找到任何 completed 参评标书。")

        blind_key_path = out_dir / "private_blind_key.json"
        if resume and blind_key_path.exists():
            blind_key = read_json(blind_key_path)
            if blind_key["case_id"] != case_cfg["case_id"] or {
                e["vendor_id"]: e["submission_sha256"] for e in blind_key["mapping"]
            } != {c["id"]: sha256_file(case_dir/"submissions"/c["submission_file"]) for c in contestants}:
                raise RuntimeError("resume submissions mismatch")
        else:
            shuf = list(contestants)
            (random.Random(seed_blind) if seed_blind else rng_sys).shuffle(shuf)
            salt = secrets.token_hex(32)
            mapping = [
                {
                    "anon_id": f"ANON-{i:02d}",
                    "vendor_id": c["id"],
                    "display_name": c["display_name"],
                    "submission_file": c["submission_file"],
                    "submission_sha256": sha256_file(case_dir / "submissions" / c["submission_file"]),
                }
                for i, c in enumerate(shuf, 1)
            ]
            blind_key = {
                "created_at_utc": datetime.now(timezone.utc).isoformat(),
                "case_id": case_cfg["case_id"],
                "salt_hex": salt,
                "mapping": mapping,
                "commitment_sha256": sha256_bytes(json.dumps({"salt_hex": salt, "mapping": mapping}, ensure_ascii=False, sort_keys=True).encode("utf-8")),
            }
            blind_key_path.write_text(json.dumps(blind_key, ensure_ascii=False, indent=2), encoding="utf-8")

        anon_entries = blind_key["mapping"]
        anon_ids = [e["anon_id"] for e in anon_entries]

    media_ocr_dir = prep_root / "media_ocr"
    media_ocr_dir.mkdir(parents=True, exist_ok=True)

    def _prep_one_sub(e: dict[str, Any]) -> None:
        aid = e["anon_id"]
        sdir = prep_root / "submissions" / aid
        mpath = manifests_dir / f"{aid}_manifest.json"
        ocr_path = media_ocr_dir / f"{aid}_media_ocr.txt"
        if not (resume and mpath.exists() and (sdir / "submission_pages.txt").exists()):
            if sdir.exists():
                shutil.rmtree(sdir)
            m_info = prepare_anonymous_submission(case_dir / "submissions" / e["submission_file"], REDACTION_JSON, sdir)
            mpath.write_text(json.dumps(m_info, ensure_ascii=False, indent=2), encoding="utf-8")
            ocr_path.write_text(extract_media_ocr_corpus(sdir / "media", REDACTION_JSON), encoding="utf-8")
        elif not ocr_path.exists():
            ocr_path.write_text(extract_media_ocr_corpus(sdir / "media", REDACTION_JSON), encoding="utf-8")

    # Step 1 锁表与全部参评标书文档预处理并发执行
    s1_json, s1_md = artifacts_dir / "stage1_locked_rubric.json", artifacts_dir / "stage1_locked_rubric.md"


    def _do_step1() -> dict[str, Any]:
        if ext_rub is not None:
            lr = json.loads(Path(ext_rub).resolve().read_text(encoding="utf-8"))
            if errs := validate_rubric_arithmetic(lr):
                raise RuntimeError(f"外部锁定评分表算术校验未通过: {errs}")
            if ext_rub.resolve() != s1_json.resolve():
                shutil.copyfile(ext_rub, s1_json)
            s1_md.write_text(render_locked_rubric_md(lr), encoding="utf-8")
            return lr
        return lock_case_rubric_symmetric(
            codex_bin=codex_bin, model=model, reasoning_effort=reasoning_effort, service_tier=service_tier,
            tender_prep_dir=tender_prep, artifacts_dir=artifacts_dir, logs_dir=logs_dir, resume=resume,
            extract_b_backend="agy-neon" if "agy-neon" in backends else "codex",
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(2, parallel + 1)) as prep_pool:
        f_rub = prep_pool.submit(_do_step1)
        f_subs = [prep_pool.submit(_prep_one_sub, e) for e in anon_entries]
        locked_rubric = f_rub.result()
        for fs in concurrent.futures.as_completed(f_subs):
            fs.result()
    if panel_cfg["locked_rubric_sha256"] not in (None, sha256_file(s1_json)):
        raise RuntimeError("locked rubric hash mismatch")
    panel_cfg["locked_rubric_sha256"] = sha256_file(s1_json)
    write_json(arch_marker, panel_cfg)
    pipeline_code_sha = compute_pipeline_code_commitment(panel_cfg)

    if not locked_rubric.get("material_sufficient_for_scoring", True):
        halt = {"schema": "bidbench.agent_judge.v2.halted", "case_id": case_cfg["case_id"], "material_sufficient_for_scoring": False, "reason": locked_rubric.get("insufficient_material_reason")}
        (out_dir / "final_summary.json").write_text(json.dumps(halt, ensure_ascii=False, indent=2), encoding="utf-8")
        if lock_rubric_only:
            raise RuntimeError(f"[材料不足熔断] {halt['reason']}")
        return halt

    tech_max = float(locked_rubric["scorable_technical_max_score"])
    if min_tech_max_gate > 0 and tech_max < min_tech_max_gate:
        raise RuntimeError(f"[抽题门槛 6 拦截] 可评纯技术满分 ({tech_max}) < {min_tech_max_gate}")

    _ACTIVE_TENDER_ALLOW_BLOB = (json.dumps(locked_rubric, ensure_ascii=False) + "\n" + (tender_prep / "tender_pages.txt").read_text(encoding="utf-8", errors="ignore")).lower()

    if lock_rubric_only:
        commitment = {
            "case_id": case_cfg["case_id"],
            "release_version": PIPELINE_RELEASE_VERSION,
            "locked_at_utc": datetime.now(timezone.utc).isoformat(),
            "judge_model": model,
            "reasoning_effort": reasoning_effort,
            "auth_channel": auth_channel,
            "tender_sha256": tender_manifest["source_sha256"],
            "agents_md_sha256": compute_agents_bundle_sha256(),
            "schemas_sha256": compute_schemas_bundle_sha256(),
            "pipeline_commitment_sha256": pipeline_code_sha,
            "locked_rubric_sha256": sha256_file(s1_json),
            "scorable_technical_max_score": tech_max,
        }
        (out_dir / "rubric_prelock_commitment.json").write_text(json.dumps(commitment, ensure_ascii=False, indent=2), encoding="utf-8")
        return commitment

    unit_ids, meta, _ = build_unit_catalog(locked_rubric)
    blocks, batches = panel_blocks(locked_rubric, len(anon_ids))
    rule_ids = list(itertools.chain.from_iterable(batches))
    if set(rule_ids) & set(unit_ids):
        raise ValueError("rule and unit ID collision")
    probe_sheet = dict(item_ids=[it["item_id"] for it in locked_rubric["included_items"]],
                       unit_ids=unit_ids, rule_ids=rule_ids)
    aliases = seat_alias_map(anon_ids)
    alias_file = artifacts_dir/"seat_alias_map.json"
    if resume and alias_file.exists() and read_json(alias_file) != aliases:
        raise RuntimeError("resume seat_alias_map mismatch")
    write_json(alias_file, aliases)
    index = evidence_index(prep_root, anon_ids)
    codex = dict(codex_bin=codex_bin, model=model, reasoning_effort=reasoning_effort, service_tier=service_tier)

    def job(tag, role, sheet, validate):
        return dict(schema_path=SCHEMAS_DIR/f"{role}.schema.json",
                    inline_files={"answer_sheet.json": json.dumps(sheet, ensure_ascii=False)},
                    out_json_path=artifacts_dir/f"{tag}.json", events_log_path=logs_dir/f"{tag}.events.jsonl",
                    validator=validate)

    def cached(kwargs):
        if resume and kwargs["out_json_path"].exists():
            if not kwargs["events_log_path"].is_file():
                raise RuntimeError("resume missing session log")
            data = read_json(kwargs["out_json_path"])
            log_name = kwargs["events_log_path"].name
            with kwargs["events_log_path"].open(encoding="utf-8") as stream:
                if log_name.endswith("_pi-neon.events.jsonl"):
                    if scrub_pi_result(parse_pi_events(stream)[1], _ACTIVE_TENDER_ALLOW_BLOB) != data:
                        raise RuntimeError("resume Pi output mismatch")
                elif log_name.endswith("_agy-neon.events.jsonl"):
                    if scrub_pi_result(parse_agy_transcript(stream, expected_model=AGY_MODEL)[1], _ACTIVE_TENDER_ALLOW_BLOB) != data:
                        raise RuntimeError("resume Agy output mismatch")
                else:
                    raw_res = parse_codex_events(stream)[1]
                    checked_res = raw_res if log_name.startswith("stage1_") else scrub_pi_result(raw_res, _ACTIVE_TENDER_ALLOW_BLOB)
                    if checked_res != data:
                        raise RuntimeError("resume Codex output mismatch")
            check_schema(data, kwargs["schema_path"])
            kwargs["validator"](data)
            return data

    def probe(aid, slot):
        backend = slots[slot]
        kwargs = job(f"stage2_probe_{aid}_{slot}", "probe", probe_sheet,
                     lambda data: check_probe(data, aid, probe_sheet, index))
        if (result := cached(kwargs)) is not None:
            return result
        sub = prep_root/"submissions"/aid
        if backend == "pi-neon":
            return run_isolated_pi(case_dir=case_dir, out_dir=out_dir, mount_map={"AGENTS.md": AGENTS_DIR/"probe.md", "submission": sub,
                                               "tender": tender_prep, "locked_rubric.json": s1_json}, **kwargs)
        if backend == "agy-neon":
            return run_isolated_agy(case_dir=case_dir, out_dir=out_dir, mount_map={"AGENTS.md": AGENTS_DIR/"probe.md", "submission": sub,
                                               "tender": tender_prep, "locked_rubric.json": s1_json}, **kwargs)
        return run_isolated_codex(mount_map={"AGENTS.md": AGENTS_DIR/"probe.md", "submission": sub,
                                             "tender": tender_prep, "locked_rubric.json": s1_json}, **codex, **kwargs)

    briefs = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=parallel) as pool:
        jobs = {(a,b): pool.submit(probe,a,b) for a in anon_ids for b in slots}
        for a in anon_ids:
            briefs[a] = merge_probes({b: jobs[a,b].result() for b in slots})
            write_json(artifacts_dir/f"stage2_brief_{a}.json", briefs[a])

    def cross(tag, role, seat, units, rules, docket=None):
        mapping = aliases[str(seat)]
        mounts = {f"submissions/{c}": prep_root/"submissions"/a for c, a in mapping.items()}
        sheet = dict(candidate_ids=list(mapping), unit_ids=units, rule_ids=rules)
        if docket:
            u_set = set(units)
            rel_shared = {c: [g for g in docket["shared_pages"][a] if u_set & set(g["unit_ids"])] for c, a in mapping.items()}
            sheet["shared_pages"] = rel_shared
            sheet["evidence"] = {
                c: {
                    t: [{k: v[k] for k in ("support_quotes", "counter_quotes", "counter_search_scope")} for v in panel[a, t]]
                    for t in dict.fromkeys([*units, *(u for g in rel_shared[c] for u in g["unit_ids"]), *rules])
                }
                for c, a in mapping.items()
            }
        def validate(data):
            return unpack_panel(data, mapping, units, rules, meta, index)
        kwargs = job(tag, role, sheet, validate)
        kwargs["inline_files"]["contestant_briefs.json"] = json.dumps({c: briefs[a] for c,a in mapping.items()}, ensure_ascii=False)
        data = cached(kwargs)
        if data is None:
            if role == "cross_scorer":
                data = run_isolated_codex(mount_map={"AGENTS.md": AGENTS_DIR/"cross_scorer.md", **mounts,
                                          "tender": tender_prep, "locked_rubric.json": s1_json}, **codex, **kwargs)
            elif role == "cross_compliance":
                data = run_isolated_codex(mount_map={"AGENTS.md": AGENTS_DIR/"cross_compliance.md", **mounts,
                                          "tender": tender_prep, "locked_rubric.json": s1_json}, **codex, **kwargs)
            else:
                data = run_isolated_codex(mount_map={"AGENTS.md": AGENTS_DIR/"cross_verifier.md", **mounts,
                                          "tender": tender_prep, "locked_rubric.json": s1_json}, **codex, **kwargs)
        return validate(data)

    panel, keys = {}, {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=parallel) as pool:
        jobs = [pool.submit(cross, f"stage3_{role}_{i}_r{seat}", role, seat,
                            ids if role == "cross_scorer" else [], ids if role == "cross_compliance" else [])
                for role, groups in (("cross_scorer", blocks), ("cross_compliance", batches))
                for i, ids in enumerate(groups, 1) for seat in range(1, 4)]
        for future in jobs:
            for key, vote in future.result().items():
                panel.setdefault(key, []).append(vote)
        docket = review_sheet(panel, anon_ids, meta, rule_ids, blocks)
        write_json(artifacts_dir/"stage4_review.json", docket)
        v_batches = verifier_batches(docket, len(anon_ids))
        if v_batches:
            jobs = [pool.submit(cross, f"stage4_cross_verifier_v{v}" if i == 1 else f"stage4_cross_verifier_{i}_v{v}",
                                "cross_verifier", v, u_b, r_b, docket)
                    for i, (u_b, r_b) in enumerate(v_batches, 1) for v in (1, 2)]
            for future in jobs:
                for key, vote in future.result().items():
                    keys.setdefault(key, []).append(vote)
    stage3_final, computed_totals, quote_audit, pooled_sw_100 = finalize_panel(
        locked_rubric, anon_ids, blocks, panel, keys, docket)
    for aid, final in stage3_final.items():
        write_json(artifacts_dir/f"stage3_final_{aid}.json", final)

    no_score_labels = {"operator_error": "主办方操作失误（无分）", "refused": "拒测（无分）", "access_restricted": "访问受限，原因未确认（无分）"}
    failed_summary, z_i, n_i = [], 0, 0
    for fc in failed_contestants:
        st_fc = fc["generation_status"]
        if st_fc in no_score_labels:
            n_i += 1
            failed_summary.append({
                "failed_code": f"NOSCORE-{n_i:02d}", "vendor_id": fc["id"], "display_name": fc["display_name"],
                "submission_file": fc.get("submission_file") or "", "generation_status": st_fc, "has_formal_score": False,
                "no_score_label": no_score_labels[st_fc], "failure_reason": fc["failure_reason"], "technical_score": None,
                "technical_max_score": tech_max, "score_rate_pct": None, "score_100": None, "rank": None,
                "disqualification_summary": "未参评/无分单列",
            })
        else:
            z_i += 1
            failed_summary.append({
                "failed_code": f"FAILED-{z_i:02d}", "vendor_id": fc["id"], "display_name": fc["display_name"],
                "submission_file": fc.get("submission_file") or "", "generation_status": st_fc, "has_formal_score": True,
                "no_score_label": "", "failure_reason": fc["failure_reason"], "technical_score": 0.0,
                "technical_max_score": tech_max, "score_rate_pct": 0.0, "score_100": 0.0, "rank": len(anon_ids) + 1,
                "disqualification_summary": "无有效文稿",
            })

    with _VISION_ALERTS_LOCK:
        alerts = list(_VISION_BRAND_ALERTS)
    unblind_lookup = {e["anon_id"]: e for e in anon_entries}

    (out_dir / "final_anonymous_report.md").write_text(
        build_markdown_report(
            locked_rubric=locked_rubric, computed_totals=computed_totals, stage3_final=stage3_final,
            quote_audit=quote_audit, pooled_sw_100=pooled_sw_100,
            unblind_map=None, failed_entries=failed_summary, vision_brand_alerts=alerts,
        ),
        encoding="utf-8",
    )
    (out_dir / "final_unblinded_calibration_report.md").write_text(
        build_markdown_report(
            locked_rubric=locked_rubric, computed_totals=computed_totals, stage3_final=stage3_final,
            quote_audit=quote_audit, pooled_sw_100=pooled_sw_100,
            unblind_map=unblind_lookup, failed_entries=failed_summary, vision_brand_alerts=alerts,
        ),
        encoding="utf-8",
    )

    sc_dir = out_dir / "contestant_scorecards"
    sc_dir.mkdir(parents=True, exist_ok=True)
    for aid in anon_ids:
        ct, u = computed_totals[aid], unblind_lookup[aid]
        sc = {
            "schema": "bidbench.scorecard.v2", "release_version": PIPELINE_RELEASE_VERSION, "run_tag": "official", "generation_status": "completed",
            "case_id": case_cfg["case_id"], "vendor_id": u["vendor_id"], "product_name": u["display_name"],
            "submission_file": u["submission_file"], "submission_sha256": u["submission_sha256"], "anon_id": aid,
            "judge_model": model, "reasoning_effort": reasoning_effort, "technical_score": ct["technical_score"],
            "technical_max_score": ct["technical_max_score"], "score_100": ct["score_100"], "score_rate_pct": ct["score_rate_pct"],
            "se_100": ct["se_100"], "panel_raw_totals": ct["panel_raw_totals"],
            "raw_total": ct["score_100"], "final_total": ct["score_100"],
            "rank": ct["rank"], "rank_lo": ct["rank_lo"], "rank_hi": ct["rank_hi"], "valid_rank": ct["valid_rank"],
            "rank_status": ct["rank_status"],
            "compliance_status": ct["compliance_status"],
            "substantive_pass": ct["substantive_pass"],
            "independent_disqualification_count": ct["independent_disqualification_count"],
            "disqualified_clause_count": ct["disqualified_clause_count"],
            "disqualification_summary": ct["disqualification_summary"],
            "triggered_disqualifications": ct["triggered_disqualifications"],
            "subthreshold_accumulated_notices": ct["subthreshold_accumulated_notices"],
            "se_estimable": ct["se_estimable"], "se_delta_100": ct["se_delta_100"],
            "quote_verification": quote_audit[aid],
        }
        (sc_dir / f"{u['vendor_id']}_scorecard.json").write_text(json.dumps(sc, ensure_ascii=False, indent=2), encoding="utf-8")

    for fe in failed_summary:
        hf = bool(fe["has_formal_score"])
        sc = {
            "schema": "bidbench.scorecard.v2", "release_version": PIPELINE_RELEASE_VERSION, "run_tag": "official", "generation_status": fe["generation_status"],
            "has_formal_score": hf, "failure_reason": fe["failure_reason"], "case_id": case_cfg["case_id"],
            "vendor_id": fe["vendor_id"], "product_name": fe["display_name"], "submission_file": fe["submission_file"],
            "anon_id": fe["failed_code"], "judge_model": model, "reasoning_effort": reasoning_effort,
            "technical_score": 0.0 if hf else None, "technical_max_score": tech_max,
            "score_100": 0.0 if hf else None, "score_rate_pct": 0.0 if hf else None,
            "raw_total": 0.0 if hf else None, "final_total": 0.0 if hf else None,
            "rank": fe["rank"] if hf else None, "rank_status": "产品失败或超时未完赛（0.0分）" if hf else fe["no_score_label"],
            "substantive_pass": False, "disqualified_clause_count": 0, "disqualification_summary": fe["disqualification_summary"],
            "triggered_disqualifications": [],
        }
        (sc_dir / f"{fe['vendor_id']}_scorecard.json").write_text(json.dumps(sc, ensure_ascii=False, indent=2), encoding="utf-8")

    min_step = float(locked_rubric.get("min_nonzero_tier_step", 0.0) or 0.0)
    summary = {
        "schema": "bidbench.agent_judge.v2.hardened",
        "pipeline_architecture": PIPELINE_ARCH_VERSION,
        "release_version": PIPELINE_RELEASE_VERSION,
        "panel_config": panel_cfg,
        "probe_backends": backends, "s_cross_100": pooled_sw_100, "se_estimable": pooled_sw_100 is not None,
        "se_100": computed_totals[anon_ids[0]]["se_100"],
        "pipeline_commitment_sha256": pipeline_code_sha,
        "schemas_sha256": compute_schemas_bundle_sha256(),
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "case_id": case_cfg["case_id"],
        "project_title": locked_rubric["project_title"],
        "judge_model": model,
        "reasoning_effort": reasoning_effort,
        "service_tier": service_tier or "default",
        "auth_channel": auth_channel,
        "agents_md_sha256": compute_agents_bundle_sha256(),
        "tender_sha256": tender_manifest["source_sha256"],
        "locked_rubric_sha256": sha256_file(s1_json),
        "blind_key_commitment_sha256": blind_key["commitment_sha256"],
        "scorable_technical_max_score": tech_max,
        "min_nonzero_tier_step": min_step,
        "pooled_within_bid_sd_100": pooled_sw_100,
        "scoreboard": sorted(
            [
                {
                    **computed_totals[a],
                    "vendor_id": unblind_lookup[a]["vendor_id"],
                    "display_name": unblind_lookup[a]["display_name"],
                    "quote_verification": quote_audit[a],
                }
                for a in anon_ids
            ],
            key=lambda x: (int(x["rank"]), -float(x["score_rate_pct"]), x["anon_id"]),
        ),
        "failed_contestants": failed_summary,
        "vision_brand_watermark_alerts": alerts,
        "dispute_rechecks": [],
    }
    (out_dir / "final_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description="BidBench 纯流程控制多评委面板与双钥核验组织者")
    ap.add_argument("--case-dir", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--model", default="gpt-6.3-astra")
    ap.add_argument("--effort", default="max")
    ap.add_argument("--service-tier", default=None)
    ap.add_argument("--parallel", type=int, default=3)
    ap.add_argument("--panel-size", type=int, default=3)
    ap.add_argument("--compliance-size", type=int, default=3)
    ap.add_argument("--split-mode", choices=["cross"], default="cross")
    ap.add_argument("--probe-backends", default="codex,codex")
    ap.add_argument("--z-threshold", type=float, default=2.0)
    ap.add_argument("--lock-rubric-only", action="store_true")
    ap.add_argument("--locked-rubric", default=None)
    ap.add_argument("--min-tech-max", type=float, default=0.0)
    ap.add_argument("--no-resume", action="store_true")
    ap.add_argument("--preflight", action="store_true")
    ap.add_argument("--seed-blind", default=None)
    args = ap.parse_args()
    run_pipeline(
        case_dir=Path(args.case_dir).resolve(), out_dir=Path(args.out_dir).resolve(),
        model=args.model, reasoning_effort=args.effort, service_tier=args.service_tier,
        parallel=args.parallel, panel_size=args.panel_size, compliance_size=args.compliance_size,
        split_mode=args.split_mode, probe_backends=args.probe_backends, z_threshold=args.z_threshold,
        resume=not args.no_resume, lock_rubric_only=args.lock_rubric_only,
        locked_rubric_path=Path(args.locked_rubric).resolve() if args.locked_rubric else None,
        min_tech_max_gate=args.min_tech_max, seed_blind=args.seed_blind, preflight=args.preflight,
    )


if __name__ == "__main__":
    main()
