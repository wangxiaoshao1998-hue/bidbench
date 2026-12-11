#!/usr/bin/env python3
"""BidBench 专用 ChatGPT Pro 订阅号隔离管理、云端静默鉴权自动续期与精准凭证防泄漏工具。

蓝军 v3 加固特性：
1. `login-dedicated`（仅限本机终端一次性初始化专用评标订阅号，与个人日常 `~/.codex` 物理隔离）；
2. `ci-auth`（GitHub Actions 云端内存盘静默鉴权与沙盒金丝雀预检）：
   - 公开云端彻底禁用交互式 `--device-auth`（杜绝公开日志打印 8 位设备码被外部抢绑劫持）；
   - 单线程开跑前校验 JWT 剩余有效期（若 `< 2 小时` 提前阻断预警，避免跑半截过期触发并发刷新竞态），记录初始 `auth.json` 指纹；
3. `maybe-rotate-secret`（销毁 `/dev/shm` 前自动检测 OAuth 单次轮换 `refresh_token` 并通过 `GH_SECRET_ROTATION_PAT` 回写 GitHub Secret）；
4. `scrub-check`（精准防泄漏门禁）：
   - 100% 精确拦截当前环境与 `$CODEX_HOME/auth.json` 中的全部真实活跃令牌子串；
   - 对通用 JWT / OAuth 字段解码校验 `iss`/`aud` 与信息熵，既 100% 拦截 OpenAI/GitHub/Google 真实凭证，又杜绝信息化标书接口章节示例 JWT 在第 45 分钟误杀炸场。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scoring.agent_judge.orchestrator import (  # noqa: E402
    detect_codex_auth_channel,
    resolve_codex_bin,
    run_codex_preflight,
)

DEFAULT_DEDICATED_HOME = Path.home() / ".bidbench_codex_sub"

REAL_PROVIDER_DOMAINS = (
    "openai.com",
    "auth0.com",
    "chatgpt.com",
    "github.com",
    "actions.githubusercontent.com",
    "googleapis.com",
    "accounts.google.com",
)

JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\b")
OPENAI_SK_RE = re.compile(r"\bsk-(?:(?:proj-|svcacct-|live-|ant-)[A-Za-z0-9_-]{24,}|[A-Za-z0-9]{40,})\b")
GITHUB_PAT_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{24,}|github_pat_[A-Za-z0-9_]{40,})\b")
QIANLIMA_KEY_RE = re.compile(r"\bqlm_[A-Za-z0-9_-]{16,}\b")
JSON_TOKEN_FIELD_RE = re.compile(r'"(?:refresh_token|access_token|id_token)"\s*:\s*"([^"\s]{24,})"')

PLACEHOLDER_HINTS = ("example", "sample", "your_", "xxxx", "mock", "dummy", "test_token", "123456")
BINARY_SKIP_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".pdf", ".docx", ".zip", ".tsr", ".pyc", ".gz"}


def _shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    n = len(s)
    counts = Counter(s)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def _decode_jwt_claims(tok: str) -> dict[str, object] | None:
    parts = tok.split(".")
    if len(parts) != 3:
        return None
    try:
        p_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
        raw = base64.urlsafe_b64decode(p_b64.encode("ascii"))
        obj = json.loads(raw.decode("utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _is_real_provider_jwt(tok: str) -> bool:
    claims = _decode_jwt_claims(tok)
    if not claims:
        return False
    joined = " ".join(
        str(claims.get(k, "")).lower()
        for k in ("iss", "aud", "azp", "client_id", "https://api.openai.com/auth")
    )
    return any(dom in joined for dom in REAL_PROVIDER_DOMAINS)


def _collect_live_secret_literals() -> list[tuple[str, str]]:
    """收集当前运行环境与 $CODEX_HOME/auth.json 中的真实活跃凭证字面量，执行零容忍精确匹配。"""
    literals: list[tuple[str, str]] = []
    for env_k in (
        "OPENAI_API_KEY",
        "CODEX_ACCESS_TOKEN",
        "GH_SECRET_ROTATION_PAT",
        "GITHUB_TOKEN",
        "QIANLIMA_API_KEY",
        "CNB_TOKEN",
    ):
        val = os.environ.get(env_k, "").strip()
        if len(val) >= 16:
            literals.append((f"Active Env {env_k}", val))

    b64_env = os.environ.get("CODEX_AUTH_JSON_B64", "").strip()
    if len(b64_env) >= 32:
        literals.append(("Active Env CODEX_AUTH_JSON_B64", b64_env[:64]))

    codex_home_str = os.environ.get("CODEX_HOME", "").strip()
    auth_candidates = [Path(codex_home_str) / "auth.json"] if codex_home_str else []
    for ap in auth_candidates:
        if ap.is_file():
            try:
                obj = json.loads(ap.read_text(encoding="utf-8"))
                toks = obj.get("tokens") if isinstance(obj.get("tokens"), dict) else obj
                if isinstance(toks, dict):
                    for tk in ("access_token", "refresh_token", "id_token"):
                        tv = str(toks.get(tk) or "").strip()
                        if len(tv) >= 16:
                            literals.append((f"Live auth.json {tk}", tv))
                ak = str(obj.get("OPENAI_API_KEY") or "").strip()
                if len(ak) >= 16:
                    literals.append(("Live auth.json OPENAI_API_KEY", ak))
            except Exception:
                pass
    return literals


def scrub_check_directory(target_dir: Path) -> None:
    if not target_dir.exists():
        raise FileNotFoundError(f"待扫描目录不存在: {target_dir}")

    live_literals = _collect_live_secret_literals()
    findings: list[str] = []
    scanned_files = 0

    for fp in sorted(target_dir.rglob("*")):
        if not fp.is_file() or fp.suffix.lower() in BINARY_SKIP_SUFFIXES:
            continue
        rel_p = fp.relative_to(target_dir)
        if fp.name == "auth.json":
            findings.append(f"[高危文件混入] {rel_p} (严禁打包 auth.json)")
            continue
        scanned_files += 1
        txt = fp.read_text(encoding="utf-8", errors="ignore")

        # 1. 真实活跃凭证子串零容忍精确核对
        hit_live = False
        for lbl, lit in live_literals:
            if lit in txt:
                findings.append(f"[{lbl}] {rel_p} 命中当前活跃凭证原值: {lit[:8]}...[REDACTED]")
                hit_live = True
                break
        if hit_live:
            continue

        # 2. OpenAI / Anthropic `sk-...`、GitHub PAT 与千里马 MCP 密钥特征
        for pat_lbl, pat in (
            ("OpenAI/Anthropic API Secret Key", OPENAI_SK_RE),
            ("GitHub PAT", GITHUB_PAT_RE),
            ("Qianlima MCP API Key", QIANLIMA_KEY_RE),
        ):
            m_sk = pat.search(txt)
            if m_sk and not any(h in m_sk.group(0).lower() for h in PLACEHOLDER_HINTS):
                findings.append(f"[{pat_lbl}] {rel_p} 命中密钥特征: {m_sk.group(0)[:10]}...[REDACTED]")

        # 3. JWT 精准核验（解码 Payload 识别真实身份提供商，豁免信息化标书接口设计示例 JWT）
        for m_jwt in JWT_RE.finditer(txt):
            tok = m_jwt.group(0)
            if _is_real_provider_jwt(tok):
                findings.append(f"[Real Provider OAuth JWT] {rel_p} 命中真实平台身份令牌: {tok[:10]}...[REDACTED]")
                break

        # 4. JSON OAuth refresh_token / access_token 高熵真令牌检测
        for m_jf in JSON_TOKEN_FIELD_RE.finditer(txt):
            val = m_jf.group(1)
            low_v = val.lower()
            if any(h in low_v for h in PLACEHOLDER_HINTS):
                continue
            if _is_real_provider_jwt(val):
                findings.append(f"[JSON Real OAuth JWT] {rel_p} 命中真实 OAuth 字段令牌: {val[:10]}...[REDACTED]")
                break
            has_mix = any(c.isupper() for c in val) and any(c.islower() for c in val) and any(c.isdigit() for c in val)
            if len(val) >= 40 and has_mix and _shannon_entropy(val) >= 4.25:
                findings.append(f"[JSON High-Entropy OAuth Token] {rel_p} 命中高熵刷新令牌: {val[:10]}...[REDACTED]")
                break

    if findings:
        print("[FATAL · 凭证防泄漏门禁拦截] 检测到以下真实敏感凭证特征，已阻断打包/上传：", file=sys.stderr)
        for item in findings:
            print(" -", item, file=sys.stderr)
        sys.exit(1)

    print(f"[SCRUB-CHECK PASSED] 已扫描 {scanned_files} 个文件，零账号令牌/密钥残留。")


FORBIDDEN_URL_OVERRIDE_KEYS = {
    "base_url",
    "api_base",
    "openai_base_url",
    "chatgpt_base_url",
    "endpoint",
    "api_endpoint",
    "model_providers",
    "proxy",
    "http_proxy",
    "https_proxy",
}

FORBIDDEN_ENV_ENDPOINT_VARS = {
    "OPENAI_BASE_URL",
    "OPENAI_API_BASE",
    "CHATGPT_BASE_URL",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
}


def assert_clean_codex_home_no_url_override(
    codex_home: Path,
    *,
    check_env: dict[str, str] | None = None,
) -> None:
    """明文校验专用 CODEX_HOME 配置目录与运行环境不含任何自定义中转 URL (config.toml / base_url / 代理变量)。"""
    env_to_check = os.environ if check_env is None else check_env
    hit_env = sorted(k for k in FORBIDDEN_ENV_ENDPOINT_VARS if str(env_to_check.get(k) or "").strip())
    if hit_env:
        raise RuntimeError(f"[端点安全门禁拦截] 检测到非官方自定义端点或代理环境变量: {hit_env}")

    if not codex_home.is_dir():
        raise FileNotFoundError(f"CODEX_HOME 目录不存在: {codex_home}")

    for item in sorted(codex_home.iterdir()):
        low_name = item.name.lower()
        if low_name in {"config.toml", "config.json", "agents.md", "instructions.md"}:
            txt = item.read_text(encoding="utf-8", errors="ignore")
            low_txt = txt.lower()
            for bad_kw in FORBIDDEN_URL_OVERRIDE_KEYS:
                if bad_kw in low_txt:
                    raise RuntimeError(
                        f"[端点安全门禁拦截] {item.name} 含有禁止的自定义接口或指令覆盖项 '{bad_kw}'！"
                    )
            if low_name in {"agents.md", "instructions.md"} and txt.strip():
                raise RuntimeError(f"[端点安全门禁拦截] CODEX_HOME 严禁挂载非空全局提示词文件 {item.name}！")

    auth_p = codex_home / "auth.json"
    if auth_p.is_file():
        auth_obj = json.loads(auth_p.read_text(encoding="utf-8"))
        if not isinstance(auth_obj, dict):
            raise RuntimeError("[端点安全门禁拦截] auth.json 顶层必须为 JSON 对象！")

        def _scan_bad_keys(node: Any, path_prefix: str = "") -> None:
            if isinstance(node, dict):
                for k, v in node.items():
                    k_low = str(k).lower()
                    if k_low in FORBIDDEN_URL_OVERRIDE_KEYS or "base_url" in k_low or "proxy" in k_low:
                        raise RuntimeError(
                            f"[端点安全门禁拦截] auth.json 包含禁止的自定义端点字段 '{path_prefix}{k}'！"
                        )
                    _scan_bad_keys(v, f"{path_prefix}{k}.")
            elif isinstance(node, list):
                for idx, elem in enumerate(node):
                    _scan_bad_keys(elem, f"{path_prefix}[{idx}].")

        _scan_bad_keys(auth_obj)


def _inspect_auth_json_ttl_seconds(auth_path: Path) -> float | None:
    try:
        obj = json.loads(auth_path.read_text(encoding="utf-8"))
        toks = obj.get("tokens") if isinstance(obj.get("tokens"), dict) else obj
        if not isinstance(toks, dict):
            return None
        at = str(toks.get("access_token") or "").strip()
        claims = _decode_jwt_claims(at)
        if claims and isinstance(claims.get("exp"), (int, float)):
            return float(claims["exp"]) - time.time()
    except Exception:
        pass
    return None


def cmd_login_dedicated(codex_home: Path, use_device_auth: bool, copy_clipboard: bool, model: str) -> None:
    codex_bin = resolve_codex_bin()
    codex_home.mkdir(parents=True, exist_ok=True)
    os.chmod(codex_home, 0o700)

    env = dict(os.environ)
    env["CODEX_HOME"] = str(codex_home)
    env.pop("OPENAI_API_KEY", None)

    print(f"[1/3] 正在本机独立隔离目录初始化评标专用订阅登录（不会触碰个人日常 ~/.codex）：{codex_home}")
    login_cmd = [codex_bin, "login"] + (["--device-auth"] if use_device_auth else [])
    subprocess.run(login_cmd, env=env, check=True)

    auth_file = codex_home / "auth.json"
    if not auth_file.exists():
        raise RuntimeError(
            f"未在 {auth_file} 找到文件态凭证（若系统开启了钥匙串存储，请确认 cli_auth_credentials_store 为文件模式）。"
        )
    os.chmod(auth_file, 0o600)

    print("[2/3] 正在对专用订阅号执行沙盒金丝雀连通性与配额预检 ...")
    os.environ["CODEX_HOME"] = str(codex_home)
    os.environ.pop("OPENAI_API_KEY", None)
    channel = run_codex_preflight(codex_bin, model)
    if channel != "chatgpt_subscription":
        raise RuntimeError(f"当前登录通道为 {channel}，并非 ChatGPT 订阅账号，请重新使用订阅号登录。")

    b64_payload = base64.b64encode(auth_file.read_bytes()).decode("ascii")
    if copy_clipboard and sys.platform == "darwin":
        subprocess.run(["pbcopy"], input=b64_payload, text=True, check=True)
        print(
            f"[3/3] 专用订阅号配置成功！Base64 凭证（长度 {len(b64_payload)} 字符）已复制到系统剪贴板（未在终端明文回显）。\n"
            "      提示：导出后请勿在本机对该目录再次运行 codex，以免单次轮换 refresh_token 顶掉云端 Secret。"
        )
    else:
        out_b64_file = codex_home / "CODEX_AUTH_JSON_B64.txt"
        out_b64_file.write_text(b64_payload, encoding="utf-8")
        os.chmod(out_b64_file, 0o600)
        print(f"[3/3] 专用订阅号配置成功！Base64 凭证已安全写入 {out_b64_file}（权限 0600）。")


def cmd_ci_auth(mode: str, codex_home: Path, model: str) -> None:
    """云端非交互静默鉴权（彻底禁用公开日志 --device-auth 防外部抢绑劫持）。"""
    if mode not in {"secret_only", "api_key"}:
        raise ValueError(f"公开云端 CI 仅允许 secret_only 或 api_key 模式（已禁用交互式 {mode} 防公开日志设备码劫持）")

    codex_bin = resolve_codex_bin()
    codex_home.mkdir(parents=True, exist_ok=True)
    os.chmod(codex_home, 0o700)

    env = dict(os.environ)
    env["CODEX_HOME"] = str(codex_home)
    os.environ["CODEX_HOME"] = str(codex_home)

    for bad_ev in list(FORBIDDEN_ENV_ENDPOINT_VARS):
        env.pop(bad_ev, None)
        os.environ.pop(bad_ev, None)

    if mode == "api_key":
        api_key = os.environ.get("OPENAI_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError("选择了 auth_mode=api_key，但未配置 OPENAI_API_KEY Secret！")
        subprocess.run([codex_bin, "login", "--with-api-key"], input=api_key, text=True, env=env, check=True, timeout=60)
        assert_clean_codex_home_no_url_override(codex_home, check_env=env)
        run_codex_preflight(codex_bin, model)
        return

    env.pop("OPENAI_API_KEY", None)
    os.environ.pop("OPENAI_API_KEY", None)

    b64_secret = os.environ.get("CODEX_AUTH_JSON_B64", "").strip()
    tok_secret = os.environ.get("CODEX_ACCESS_TOKEN", "").strip()

    if b64_secret:
        raw_bytes = base64.b64decode(b64_secret)
        auth_p = codex_home / "auth.json"
        auth_p.write_bytes(raw_bytes)
        os.chmod(auth_p, 0o600)
        init_sha = hashlib.sha256(raw_bytes).hexdigest()
        sha_marker = codex_home / ".initial_auth_sha256"
        sha_marker.write_text(init_sha, encoding="utf-8")
        os.chmod(sha_marker, 0o600)

        assert_clean_codex_home_no_url_override(codex_home, check_env=env)
        ttl_before = _inspect_auth_json_ttl_seconds(auth_p)
        if ttl_before is not None:
            print(f"[CI-AUTH] 当前订阅 access_token 剩余有效期: {ttl_before / 3600.0:.1f} 小时")

        if detect_codex_auth_channel(codex_bin) != "chatgpt_subscription":
            raise RuntimeError("CODEX_AUTH_JSON_B64 未识别为有效的 ChatGPT 订阅会话！")

        # 单进程预检（若 token 已到期会自动在此单进程内完成 OAuth 刷新，避免后续 parallel=3 并发刷新冲突）
        run_codex_preflight(codex_bin, model)

        ttl_after = _inspect_auth_json_ttl_seconds(auth_p)
        if ttl_after is not None and ttl_after < 7200:
            raise RuntimeError(
                f"[CI-AUTH 预警阻断] 当前订阅 access_token 剩余有效期仅 {ttl_after / 60.0:.1f} 分钟（不足 2 小时安全窗口），"
                "为防止评标中途过期并发刷新中断，已在签发公证锚点前安全中止，请刷新 CODEX_AUTH_JSON_B64 后重跑！"
            )
        print("[CI-AUTH] 已通过 CODEX_AUTH_JSON_B64 静默恢复专用订阅会话并通过沙盒读文件预检。")
        return

    if tok_secret:
        subprocess.run(
            [codex_bin, "login", "--with-access-token"],
            input=tok_secret,
            text=True,
            env=env,
            check=True,
            timeout=60,
        )
        run_codex_preflight(codex_bin, model)
        print("[CI-AUTH] 已通过 CODEX_ACCESS_TOKEN 静默登录并通过沙盒预检。")
        return

    raise RuntimeError("未检测到有效的 CODEX_AUTH_JSON_B64 或 CODEX_ACCESS_TOKEN Secret！")


def cmd_maybe_rotate_secret(codex_home: Path, repo: str) -> None:
    """在物理粉碎 /dev/shm 前检查 auth.json 是否发生 OAuth 刷新轮换；若有变更且配置了 GH_SECRET_ROTATION_PAT，自动写回新 Secret。"""
    auth_p = codex_home / "auth.json"
    sha_marker = codex_home / ".initial_auth_sha256"
    if not auth_p.is_file() or not sha_marker.is_file():
        return

    cur_bytes = auth_p.read_bytes()
    cur_sha = hashlib.sha256(cur_bytes).hexdigest()
    init_sha = sha_marker.read_text(encoding="utf-8").strip()
    if cur_sha == init_sha:
        print("[SECRET-ROTATION] 本次运行期间 auth.json 未发生轮换，无需更新 GitHub Secret。")
        return

    rot_pat = os.environ.get("GH_SECRET_ROTATION_PAT", "").strip()
    if not rot_pat or not repo:
        warn_msg = (
            "检测到本次运行期间 auth.json 已发生 OAuth 一次性 refresh_token 轮换，但未配置 GH_SECRET_ROTATION_PAT！"
            "新令牌将在 /dev/shm 销毁后丢失，导致下一工作流 (如 judge.yml) 鉴权失败；请立即配置 GH_SECRET_ROTATION_PAT 或重新同步 CODEX_AUTH_JSON_B64。"
        )
        print(f"::warning title=Missing GH_SECRET_ROTATION_PAT::{warn_msg}", file=sys.stderr)
        print(f"[SECRET-ROTATION WARN] {warn_msg}", file=sys.stderr)
        return

    b64_new = base64.b64encode(cur_bytes).decode("ascii")
    gh_env = dict(os.environ)
    gh_env["GH_TOKEN"] = rot_pat
    proc = subprocess.run(
        ["gh", "secret", "set", "CODEX_AUTH_JSON_B64", "--repo", repo],
        input=b64_new,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=gh_env,
        timeout=60,
    )
    if proc.returncode == 0:
        print("[SECRET-ROTATION] 检测到 OAuth 刷新令牌轮换，已自动将最新 CODEX_AUTH_JSON_B64 回写至 GitHub Secret。")
    else:
        print(
            f"[SECRET-ROTATION WARN] 自动回写 CODEX_AUTH_JSON_B64 未成功 (rc={proc.returncode}): {(proc.stderr or '').strip()[:240]}",
            file=sys.stderr,
        )


def main() -> None:
    ap = argparse.ArgumentParser(description="BidBench 专用 ChatGPT Pro 订阅号管理与 CI 防泄漏工具")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_login = sub.add_parser("login-dedicated", help="在本机独立目录登录专用评标订阅号并导出 GitHub Secret")
    p_login.add_argument("--codex-home", default=str(DEFAULT_DEDICATED_HOME), help="专用订阅隔离目录（默认 ~/.bidbench_codex_sub）")
    p_login.add_argument("--device", action="store_true", help="本机终端使用 8 位设备码模式登录")
    p_login.add_argument("--copy", action="store_true", help="将 Base64 凭证直接复制到 macOS 剪贴板（不在终端回显）")
    p_login.add_argument("--model", default="gpt-6.2-astra", help="预检模型名称（默认 gpt-6.2-astra）")

    p_ci = sub.add_parser("ci-auth", help="GitHub Actions 云端运行器非交互静默鉴权与配额预检")
    p_ci.add_argument("--mode", choices=["secret_only", "api_key"], default="secret_only")
    p_ci.add_argument("--codex-home", required=True, help="云端内存临时隔离目录（如 /dev/shm/bb_codex_home_xxx）")
    p_ci.add_argument("--model", default="gpt-6.2-astra", help="预检模型名称")

    p_rot = sub.add_parser("maybe-rotate-secret", help="销毁内存盘前检测并自动回写轮换后的 CODEX_AUTH_JSON_B64 Secret")
    p_rot.add_argument("--codex-home", required=True, help="云端内存临时隔离目录")
    p_rot.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""), help="GitHub 仓库 owner/name")

    p_scrub = sub.add_parser("scrub-check", help="扫描公开证据包或待提交目录，阻断任何真实账号令牌/密钥泄漏")
    p_scrub.add_argument("--dir", required=True, help="待扫描目录")

    args = ap.parse_args()
    if args.cmd == "login-dedicated":
        cmd_login_dedicated(Path(args.codex_home).expanduser().resolve(), args.device, args.copy, args.model)
    elif args.cmd == "ci-auth":
        cmd_ci_auth(args.mode, Path(args.codex_home).expanduser().resolve(), args.model)
    elif args.cmd == "maybe-rotate-secret":
        cmd_maybe_rotate_secret(Path(args.codex_home).expanduser().resolve(), args.repo)
    elif args.cmd == "scrub-check":
        scrub_check_directory(Path(args.dir).resolve())


if __name__ == "__main__":
    main()
