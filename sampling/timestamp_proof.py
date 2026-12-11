"""第三方不可篡改时间戳与腾讯 CNB 公开平台封存模块。

在未来一期 drand 开奖之前，连续完成三道外部第三方定锚：
1. 向全球权威 CA（DigiCert + Apple）申请 RFC 3161 时间戳电子公章（.tsr），并用本地根证书链验签；
2. 将当日 pool.csv、commitment.json 与 .tsr 推送至腾讯 CNB 公开 Git 仓库（凭据仅通过单次 HTTP 头传递，绝不写入 .git/config）；
3. 调用 CNB OpenAPI 创建公开封存 Issue，获取腾讯服务器生成的不可篡改 created_at 时间戳并落盘 cnb-issue.json。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import tempfile
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TSA_SERVERS = (
    ("digicert", "DigiCert", "http://timestamp.digicert.com"),
    ("apple", "Apple", "http://timestamp.apple.com/ts01"),
)

DEFAULT_CNB_REPO = "bidbench2026/bidbench"
CNB_GIT_HOST = "https://cnb.cool"
CNB_API_BASE = "https://api.cnb.cool"


def find_openssl_and_cafile() -> tuple[str, str]:
    openssl_bin = "openssl"
    for cand in (
        "/opt/homebrew/opt/openssl@3/bin/openssl",
        "/opt/homebrew/bin/openssl",
        "/usr/bin/openssl",
    ):
        if Path(cand).exists():
            openssl_bin = cand
            break

    cafile = "/etc/ssl/cert.pem"
    try:
        import certifi

        if Path(certifi.where()).exists():
            cafile = certifi.where()
    except Exception:
        for cand in ("/etc/ssl/certs/ca-certificates.crt", "/opt/homebrew/etc/openssl@3/cert.pem", "/etc/ssl/cert.pem"):
            if Path(cand).exists():
                cafile = cand
                break
    return openssl_bin, cafile


def parse_openssl_ts_time(reply_text: str) -> tuple[str, float] | tuple[None, None]:
    """从 `openssl ts -reply -text` 输出解析 GMT 时间戳。示例：Time stamp: Dec  1 09:12:49 2026 GMT"""
    m = re.search(r"Time stamp:\s*([A-Z][a-z]{2}\s+\d+\s+\d{2}:\d{2}:\d{2}\s+\d{4})\s*GMT", reply_text)
    if not m:
        return None, None
    raw = re.sub(r"\s+", " ", m.group(1).strip())
    dt = datetime.strptime(raw, "%b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ"), dt.timestamp()


def stamp_file_rfc3161(
    data_path: Path,
    out_dir: Path,
    log_fn: Any = print,
    *,
    prefix: str = "commitment",
    stop_after_first: bool = True,
) -> list[dict[str, Any]]:
    """对 data_path 申请权威 RFC 3161 时间戳并完成本地根证书链验签（v2.0 默认单权威公章即通过，第二家作为故障自动主备切换）。"""
    openssl_bin, cafile = find_openssl_and_cafile()
    results: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="bidbench_tsa_") as tmp:
        tsq_path = Path(tmp) / "query.tsq"
        subprocess.run(
            [openssl_bin, "ts", "-query", "-data", str(data_path), "-sha256", "-cert", "-out", str(tsq_path)],
            check=True,
            capture_output=True,
        )
        req_bytes = tsq_path.read_bytes()

        for slug, label, url in TSA_SERVERS:
            tsr_name = f"{prefix}_{slug}.tsr"
            tsr_path = out_dir / tsr_name
            try:
                log_fn(f">>> POST {url} [申请 {label} RFC3161 时间戳公章]", "req")
                req = urllib.request.Request(
                    url,
                    data=req_bytes,
                    headers={"Content-Type": "application/timestamp-query", "User-Agent": "BidBench-TSA/1.0"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=12) as resp:
                    tsr_bytes = resp.read()
                tsr_path.write_bytes(tsr_bytes)

                txt_proc = subprocess.run(
                    [openssl_bin, "ts", "-reply", "-in", str(tsr_path), "-text"],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                utc_iso, ts_unix = parse_openssl_ts_time(txt_proc.stdout)

                ver_proc = subprocess.run(
                    [openssl_bin, "ts", "-verify", "-data", str(data_path), "-in", str(tsr_path), "-CAfile", cafile],
                    capture_output=True,
                    text=True,
                )
                verified = ver_proc.returncode == 0 and "Verification: OK" in ver_proc.stdout
                if not verified:
                    tsr_path.unlink(missing_ok=True)
                    log_fn(
                        f"[WARN] {label} 时间戳根证书链验签未通过（已自动剔除该副章，避免污染复核包）：{(ver_proc.stderr or '').strip()[:140]}",
                        "warn",
                    )
                    continue
                log_fn(
                    f"<<< {label} 时间戳签发成功：{utc_iso} | 根证书链验签=OK",
                    "ok",
                )
                results.append(
                    {
                        "provider": label,
                        "slug": slug,
                        "url": url,
                        "tsr_file": tsr_name,
                        "stamped_target_file": data_path.name,
                        "stamped_at_utc": utc_unix_to_iso(ts_unix) if ts_unix else utc_iso,
                        "stamped_at_unix": ts_unix,
                        "verified_ok": True,
                    }
                )
                if stop_after_first:
                    break
            except Exception as exc:
                log_fn(f"[WARN] {label} 时间戳申请失败：{exc}", "warn")

    return results


def utc_unix_to_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(iso_str: str) -> float:
    s = iso_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return datetime.fromisoformat(s).timestamp()


def _git_auth_header(token: str) -> str:
    b64 = base64.b64encode(f"cnb:{token}".encode("utf-8")).decode("ascii")
    return f"Authorization: Basic {b64}"


def ensure_git_repo(repo_root: Path, cnb_repo: str, remote_name: str = "cnb") -> str:
    """初始化 Git 仓库并使用独立命名远端（默认 `cnb`），绝不覆盖指向 GitHub 的 `origin`。"""
    if not (repo_root / ".git").exists():
        subprocess.run(["git", "init", "-b", "main"], cwd=repo_root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "BidBench Bot"], cwd=repo_root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "bot@bidbench.local"], cwd=repo_root, check=True, capture_output=True)
    remote_url = f"{CNB_GIT_HOST}/{cnb_repo}.git"
    rem = subprocess.run(["git", "remote"], cwd=repo_root, capture_output=True, text=True, check=True).stdout.split()
    if remote_name in rem:
        subprocess.run(["git", "remote", "set-url", remote_name, remote_url], cwd=repo_root, check=True, capture_output=True)
    else:
        subprocess.run(["git", "remote", "add", remote_name, remote_url], cwd=repo_root, check=True, capture_output=True)
    return remote_name


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    cur_path = env.get("PATH", "")
    if "/opt/homebrew/bin" not in cur_path:
        env["PATH"] = f"/opt/homebrew/bin:{cur_path}" if cur_path else "/opt/homebrew/bin:/usr/bin:/bin"
    return env


def git_commit_and_push_cnb(
    repo_root: Path,
    paths_to_add: list[Path],
    commit_msg: str,
    cnb_repo: str,
    cnb_token: str,
    log_fn: Any = print,
    *,
    push_timeout: int = 300,
) -> str:
    """仅暂存指定路径并推送到 CNB 公开仓库（使用独立 `cnb` 远端，不触碰 GitHub `origin`），返回本次 commit SHA。令牌绝不落盘。"""
    remote_name = ensure_git_repo(repo_root, cnb_repo, remote_name="cnb")
    env = _git_env()
    rel_paths = [str(p.resolve().relative_to(repo_root.resolve())) for p in paths_to_add if p.exists()]
    if rel_paths:
        subprocess.run(["git", "add", "--"] + rel_paths, cwd=repo_root, env=env, check=True, capture_output=True)
        # 严格仅检查并提交本次指定的路径（--only），即使另一对话同时在暂存区 stage 了前端文件也绝不串入本次提交
        diff_cached = subprocess.run(["git", "diff", "--cached", "--quiet", "--"] + rel_paths, cwd=repo_root, env=env)
        if diff_cached.returncode == 1:
            subprocess.run(
                ["git", "commit", "--only", "-m", commit_msg, "--"] + rel_paths,
                cwd=repo_root,
                env=env,
                check=True,
                capture_output=True,
            )

    auth_hdr = _git_auth_header(cnb_token)

    def _do_push() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-c", f"http.extraHeader={auth_hdr}", "push", remote_name, "HEAD:main"],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=push_timeout,
        )

    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_root, env=env, capture_output=True, text=True, check=True).stdout.strip()
    log_fn(f">>> git push {CNB_GIT_HOST}/{cnb_repo}.git (commit {sha[:10]})", "req")
    push_proc = _do_push()
    if push_proc.returncode != 0 and any(
        k in (push_proc.stderr or "").lower() for k in ("non-fast-forward", "fetch first", "rejected")
    ):
        log_fn(f"[WARN] 检测到远端 {remote_name}/main 有并行更新，正在安全 fetch + rebase --autostash 后重试推送…", "warn")
        subprocess.run(
            ["git", "-c", f"http.extraHeader={auth_hdr}", "fetch", remote_name, "main"],
            cwd=repo_root,
            env=env,
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        reb = subprocess.run(
            ["git", "rebase", "--autostash", f"{remote_name}/main"],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if reb.returncode != 0:
            subprocess.run(["git", "rebase", "--abort"], cwd=repo_root, env=env, capture_output=True)
            raise RuntimeError(f"并行推送 rebase 失败（已回滚）：{reb.stderr.strip()[:240]}")
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_root, env=env, capture_output=True, text=True, check=True).stdout.strip()
        push_proc = _do_push()

    if push_proc.returncode != 0 and "content type detection error" in (push_proc.stderr or ""):
        # macOS iCloud 可能将历史已归档的 .git/lfs/objects 转为云端占位文件导致 git-lfs pre-push 扫描报错；
        # 仅提取当前 paths_to_add 内的大文件按 OID 定向推送 LFS 后执行 git push --no-verify
        log_fn("[WARN] 检测到 iCloud 历史 LFS 缓存占位，切换为当前提交新增 LFS 对象定向上传…", "warn")
        lfs_oids: list[str] = []
        for p in paths_to_add:
            p_abs = Path(p).resolve()
            files_iter = [p_abs] if p_abs.is_file() else list(p_abs.rglob("*"))
            for fp in files_iter:
                if fp.is_file() and fp.suffix.lower() in {".pdf", ".docx", ".doc", ".xlsx", ".xls", ".zip", ".mp4"}:
                    data = fp.read_bytes()
                    oid = hashlib.sha256(data).hexdigest()
                    obj_p = repo_root / ".git" / "lfs" / "objects" / oid[:2] / oid[2:4] / oid
                    obj_p.parent.mkdir(parents=True, exist_ok=True)
                    if not obj_p.exists() or obj_p.stat().st_size != len(data):
                        obj_p.write_bytes(data)
                    lfs_oids.append(oid)
        if lfs_oids:
            lfs_p = subprocess.run(
                ["git", "-c", f"http.extraHeader={auth_hdr}", "lfs", "push", remote_name, "--object-id", *sorted(set(lfs_oids))],
                cwd=repo_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=push_timeout,
            )
            if lfs_p.returncode != 0:
                raise RuntimeError(f"CNB 定向 LFS push 失败：{lfs_p.stderr.strip()[:240]}")
        push_proc = subprocess.run(
            ["git", "-c", f"http.extraHeader={auth_hdr}", "push", "--no-verify", remote_name, "HEAD:main"],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=push_timeout,
        )

    if push_proc.returncode != 0:
        raise RuntimeError(f"CNB git push 失败：{push_proc.stderr.strip()[:240]}")
    log_fn(f"<<< CNB 公开仓库推送成功：https://cnb.cool/{cnb_repo}/-/commit/{sha[:10]}", "ok")
    return sha


def _format_precommit_issue_title_and_body(
    *,
    repo_web_commit_url: str,
    commitment: dict[str, Any],
    git_sha: str,
    tsa_records: list[dict[str, Any]],
    platform_label: str,
) -> tuple[str, str]:
    td = commitment["target_date"]
    covered = commitment.get("covered_dates") or [td]
    date_desc = (
        f"`{covered[0]}`（北京时间全天）"
        if len(covered) <= 1
        else f"`{covered[0]}` 至 `{covered[-1]}`（共 {len(covered)} 个自然日合池）"
    )
    rnd = commitment["target_round"]
    seq_prefix = f"【#{int(commitment['match_seq']):03d} 开奖前封存】" if commitment.get("match_seq") is not None else "【开奖前封存】"
    title = f"{seq_prefix}{td} 候选池锁定（{commitment['pool_count']} 条 · 待开奖 drand #{rnd}）"
    tsa_lines = "\n".join(
        f"- **{r['provider']} RFC3161 公章**：`{r['stamped_at_utc']}`（文件 `{r['tsr_file']}`，验签 `{'OK' if r['verified_ok'] else 'WARN'}`）"
        for r in tsa_records
    ) or "- 未附 TSA"

    extra_v2_lines = ""
    if commitment.get("match_seq") is not None:
        extra_v2_lines += f"- **唯一正式场次号**：`#{int(commitment['match_seq']):03d}`\n"
    if commitment.get("judge_git_commit_sha"):
        extra_v2_lines += f"- **锁定评委源码 Commit**：`{commitment['judge_git_commit_sha']}`\n"
    if commitment.get("salted_pool_commitment_sha256"):
        extra_v2_lines += f"- **加盐名单承诺指纹 (`salted_pool_commitment_sha256`)**：`{commitment['salted_pool_commitment_sha256']}`\n"
    if commitment.get("launch_window_deadline_cst") and commitment.get("settlement_deadline_cst"):
        extra_v2_lines += (
            f"- **20 分钟发起截止 / 120 分钟结算截止**：`{commitment['launch_window_deadline_cst']}` / `{commitment['settlement_deadline_cst']}`\n"
        )
    commit_line = (
        f"- **仓库基准 Commit**：[`{git_sha[:12]}`]({repo_web_commit_url})\n"
        if git_sha and repo_web_commit_url
        else ""
    )
    body = (
        f"### BidBench 公开抽题开奖前封存凭证（{td}）\n\n"
        f"本 Issue 由自动化脚本在目标 `drand` 期号开奖**之前**自动提交，Issue 创建时间由 {platform_label} 官方服务器生成且公开可核验。\n\n"
        f"- **协议版本**：`{commitment['protocol_version']}`\n"
        f"{extra_v2_lines}"
        f"- **候选池覆盖区间**：{date_desc}\n"
        f"- **唯一公告总数**：`{commitment['pool_count']}` 条\n"
        f"- **`pool.csv` SHA-256**：`{commitment['pool_sha256']}`\n"
        f"- **复算脚本 `recheck.py` SHA-256**：`{commitment['script_sha256']}`\n"
        f"{commit_line}"
        f"- **锁定的未来 drand 期号**：第 **`{rnd}`** 期（预计开奖北京时间 `{commitment['target_round_time_cst']}`）\n\n"
        f"#### 权威机构 RFC 3161 时间戳电子公章\n{tsa_lines}\n\n"
        f"> 开奖与 5 家交卷指纹锁定揭题后，完整候选名单、盐值承诺与入选复核结论将自动追加在本 Issue 评论区。"
    )
    return title, body


def create_github_precommit_issue(
    github_repo: str,
    commitment: dict[str, Any],
    git_sha: str,
    tsa_records: list[dict[str, Any]],
    log_fn: Any = print,
) -> dict[str, Any]:
    """在未来 drand 期号开奖之前，通过本机已登录 gh CLI 向干净公开 GitHub 仓库创建封存承诺 Issue（任何外部观察者无需密钥即可调 GitHub 公共 API 核验服务器 created_at）。"""
    env = _git_env()
    commit_url = f"https://github.com/{github_repo}/commit/{git_sha}" if git_sha else ""
    title, body = _format_precommit_issue_title_and_body(
        repo_web_commit_url=commit_url,
        commitment=commitment,
        git_sha=git_sha,
        tsa_records=tsa_records,
        platform_label="GitHub",
    )
    api_ep = f"repos/{github_repo}/issues"
    log_fn(f">>> gh api POST {api_ep} [创建 GitHub 开奖前封存公开 Issue]", "req")
    proc = subprocess.run(
        ["gh", "api", "--method", "POST", api_ep, "--input", "-"],
        input=json.dumps({"title": title, "body": body}, ensure_ascii=False),
        text=True,
        env=env,
        capture_output=True,
        timeout=25,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"GitHub 开奖前封存 Issue 创建失败 ({github_repo}): {(proc.stderr or proc.stdout).strip()[:240]}")
    data = json.loads(proc.stdout)
    number = data.get("number")
    created_at = str(data.get("created_at") or "")
    created_unix = parse_iso_utc(created_at) if created_at else None
    web_url = str(data.get("html_url") or f"https://github.com/{github_repo}/issues/{number}")
    log_fn(f"<<< GitHub 公开封存 Issue #{number} 创建成功！服务器时间：{created_at} | {web_url}", "ok")
    return {
        "platform": "GitHub",
        "repo": github_repo,
        "issue_number": number,
        "title": title,
        "created_at": created_at,
        "created_at_unix": created_unix,
        "web_url": web_url,
        "precommit_git_sha": git_sha,
    }


def post_github_result_comment(
    github_repo: str,
    issue_number: str | int,
    beacon: dict[str, Any],
    report: dict[str, Any],
    final_git_sha: str = "",
    log_fn: Any = print,
) -> None:
    """交卷指纹锁定揭题后，在原 GitHub 开奖前封存 Issue 下追加公开结果评论。"""
    env = _git_env()
    rows = "\n".join(
        f"| 第{i}题 | #{s['rank']} | `{s['info_id']}` | {s.get('area_name', '')} | {s.get('category', '')} | {s['title']} |"
        for i, s in enumerate(report.get("selected", []), 1)
    )
    commit_line = (
        f"- **揭题归档 Commit**：[`{final_git_sha[:12]}`](https://github.com/{github_repo}/commit/{final_git_sha})\n"
        if final_git_sha
        else ""
    )
    td = report.get("target_date") or ""
    body = (
        f"### 交卷锁定揭题与顺位验件完成公示\n\n"
        f"- **公开开奖期号**：`drand` 第 `{beacon['round']}` 期（`randomness = {beacon['randomness']}`）\n"
        f"- **核验统计**：严格从顺位 `#1` 起共核验 `{report['inspected_count']}` 条，入选 `{report['selected_count']}` 题\n"
        f"{commit_line}"
        f"- **独立复算自检**：`python3 runs/{td}/recheck.py --online` 全项通过 ✅\n\n"
        f"| 题号 | 顺位 | 千里马 ID | 地区 | 类型 | 项目标题 |\n"
        f"|---|---:|---:|---|---|---|\n"
        f"{rows}\n"
    )
    api_ep = f"repos/{github_repo}/issues/{issue_number}/comments"
    proc = subprocess.run(
        ["gh", "api", "--method", "POST", api_ep, "--input", "-"],
        input=json.dumps({"body": body}, ensure_ascii=False),
        text=True,
        env=env,
        capture_output=True,
        timeout=25,
    )
    if proc.returncode == 0:
        log_fn(f"<<< 已在 GitHub Issue #{issue_number} 追加最终揭题公示评论 ✅", "ok")
    else:
        log_fn(f"[WARN] GitHub Issue #{issue_number} 揭题评论追加失败：{(proc.stderr or proc.stdout).strip()[:200]}", "warn")


def create_cnb_precommit_issue(
    cnb_repo: str,
    cnb_token: str,
    commitment: dict[str, Any],
    git_sha: str,
    tsa_records: list[dict[str, Any]],
    log_fn: Any = print,
) -> dict[str, Any]:
    """在未来 drand 期号开奖之前，向 CNB 创建公开封存 Issue，获取平台不可篡改服务器时间戳。"""
    title, body = _format_precommit_issue_title_and_body(
        repo_web_commit_url=f"https://cnb.cool/{cnb_repo}/-/commit/{git_sha}",
        commitment=commitment,
        git_sha=git_sha,
        tsa_records=tsa_records,
        platform_label="腾讯 CNB",
    )

    api_url = f"{CNB_API_BASE}/{cnb_repo}/-/issues"
    log_fn(f">>> POST {api_url} [创建开奖前封存公开 Issue]", "req")
    req = urllib.request.Request(
        api_url,
        data=json.dumps({"title": title, "body": body}, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {cnb_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "BidBench-DailyDraw/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    number = data.get("number")
    created_at = data.get("created_at", "")
    created_unix = parse_iso_utc(created_at) if created_at else None
    web_url = f"https://cnb.cool/{cnb_repo}/-/issues/{number}"
    log_fn(f"<<< CNB 公开 Issue #{number} 创建成功！服务器时间：{created_at} | {web_url}", "ok")
    return {
        "platform": "CNB",
        "repo": cnb_repo,
        "issue_number": number,
        "title": title,
        "created_at": created_at,
        "created_at_unix": created_unix,
        "web_url": web_url,
        "precommit_git_sha": git_sha,
    }


def post_cnb_result_comment(
    cnb_repo: str,
    cnb_token: str,
    issue_number: str | int,
    beacon: dict[str, Any],
    report: dict[str, Any],
    final_git_sha: str,
    log_fn: Any = print,
) -> None:
    """抽题与复算完成后，在原封存 Issue 下追加公开结果评论。"""
    rows = "\n".join(
        f"| 第{i}题 | #{s['rank']} | `{s['info_id']}` | {s.get('area_name', '')} | {s.get('category', '')} | {s['title']} |"
        for i, s in enumerate(report.get("selected", []), 1)
    )
    body = (
        f"### 开奖与顺位验件完成公示\n\n"
        f"- **公开开奖期号**：`drand` 第 `{beacon['round']}` 期（`randomness = {beacon['randomness']}`）\n"
        f"- **核验统计**：严格从顺位 `#1` 起共核验 `{report['inspected_count']}` 条，入选 `{report['selected_count']}` 题\n"
        f"- **归档 Commit**：[`{final_git_sha[:12]}`](https://cnb.cool/{cnb_repo}/-/commit/{final_git_sha})\n"
        f"- **独立复算自检**：`python3 runs/{report['target_date']}/recheck.py --online` 全项通过 ✅\n\n"
        f"| 题号 | 顺位 | 千里马 ID | 地区 | 类型 | 项目标题 |\n"
        f"|---|---:|---:|---|---|---|\n"
        f"{rows}\n"
    )
    api_url = f"{CNB_API_BASE}/{cnb_repo}/-/issues/{issue_number}/comments"
    req = urllib.request.Request(
        api_url,
        data=json.dumps({"body": body}, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {cnb_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "BidBench-DailyDraw/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            resp.read()
        log_fn(f"<<< 已在 CNB Issue #{issue_number} 追加最终 {report.get('selected_count', 1)} 题公示评论 ✅", "ok")
    except Exception:
        # 若令牌仅勾选 repo-issue:rw 而未勾 repo-notes:rw，改发一条独立结果公示 Issue（保持原封存 Issue #1 零修改）
        pub_url = f"{CNB_API_BASE}/{cnb_repo}/-/issues"
        pub_title = f"【开奖结果公示】{report['target_date']} 最终入选 {report['selected_count']} 题（对应封存 #{issue_number}）"
        pub_body = f"关联开奖前封存凭证：#{issue_number}\n\n" + body
        req2 = urllib.request.Request(
            pub_url,
            data=json.dumps({"title": pub_title, "body": pub_body}, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {cnb_token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "BidBench-DailyDraw/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req2, timeout=20) as resp2:
                d2 = json.loads(resp2.read().decode("utf-8"))
            log_fn(
                f"<<< 已发布开奖结果公示 CNB Issue #{d2.get('number')}（原封存 Issue #{issue_number} 保持未编辑状态）✅",
                "ok",
            )
        except Exception as exc2:
            log_fn(f"[WARN] CNB 结果公示通知跳过：{exc2}", "warn")
