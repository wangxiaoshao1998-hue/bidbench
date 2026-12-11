#!/usr/bin/env python3
"""BidBench v2.0 晚揭题两阶段交卷封存、云端双盲锁表与自动盲评编排器（seal_and_dispatch_cloud.py）。

彻底消除 v2.0 晚揭题模式下「本地先锁交卷指纹」与「云端 lock-rubric.yml 零成稿盲提表 + 需 runs/<batch>/selection-report.json」之间的手工推送死锁：

1. 阶段 A（`stage-a` / 全流程前半段）：
   - 5 家软件导出 `.docx`（或到达 120 分钟截止点）后，立即在本地生成 `raw-exports-manifest.json` 原件快照，锁死每份 `.docx` 的字节数、SHA-256 与任务号；
   - 将当期 `runs/<draw_batch>/` 公开复核元数据（含 `selection-report.json`、`pool.csv`、`commitment.json`、`public-precommit.json`、`*.tsr`，不含未中签大附件）以及 `cases/<case_name>/case-config.json`、`cases/<case_name>/raw-exports-manifest.json`（仅纯文本 SHA-256 指纹，不含 `.docx`）+ `cases/<case_name>/input/*` 同步至 GitHub 仓库工作树，并确保此时远端 `cases/<case_name>/submissions/` 为空（100% 满足云端盲提表零成稿物理隔离，同时让 `lock-rubric.yml` 在提表前将五家导出指纹直接签入 Sigstore Rekor，彻底堵死锁表后偷换 `xique.docx` 漏洞）；
   - （若非 `--dry-run`）推送 GitHub `main`、触发并等待 `.github/workflows/lock-rubric.yml` 完成云端双盲提表与 Rekor 签章回写（若传入 `--cnb-reveal` 且配置 `CNB_TOKEN`，同步调用 `run_daily_draw.py --reveal-only` 完成 CNB 揭题）。

2. 阶段 B（`stage-b` / 全流程后半段）：
   - 拉取云端回写的 `locked_rubric_v2.json`、`locked_rubric_v2.md` 与 `rubric_prelock_commitment.json`；
   - 调用 `build_submissions_lock` 交叉校验本地 `.docx` 与阶段 A `raw-exports-manifest.json` 哈希分毫不差后生成 `submissions-lock.json`；
   - 将 `raw-exports-manifest.json`、`submissions/*`（Git LFS）与 `submissions-lock.json` 同步至 GitHub 仓库工作树并推送 `main`，由 `on: push` 全自动触发 `.github/workflows/judge.yml` 公开盲评。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scoring.agent_judge.lock_submissions import build_submissions_lock, verify_submissions_lock  # noqa: E402

RUN_BATCH_PUBLIC_FILES = (
    "commitment.json",
    "public-precommit.json",
    "pool.csv",
    "beacon.json",
    "selection-report.json",
    "tsa-timestamps.json",
    "cnb-issue.json",
    "recheck.py",
    "逐次查验.md",
    "每日摘要.md",
)


def _env_with_hb() -> dict[str, str]:
    env = dict(os.environ)
    p = env.get("PATH", "")
    if "/opt/homebrew/bin" not in p:
        env["PATH"] = f"/opt/homebrew/bin:/usr/local/bin:{p}"
    return env


def stage_phase_a_for_rubric_lock(
    *,
    case_dir: Path,
    github_worktree: Path,
    runs_root: Path | None = None,
) -> dict[str, Any]:
    """在本地冻结 raw-exports-manifest.json，并向 GitHub 工作树拷入揭题 runs/<batch> 与零成稿 cases/<dir>/input。"""
    case_dir = case_dir.resolve()
    github_worktree = github_worktree.resolve()
    runs_base = (runs_root or (case_dir.parents[1] / "runs")).resolve()

    cfg_path = case_dir / "case-config.json"
    if not cfg_path.is_file():
        raise FileNotFoundError(f"缺少 case-config.json: {cfg_path}")

    # 1. 本地先打导出原件快照锁死 SHA-256（同时同步写回 tender_sha256 / submission_sha256）
    snap_doc = build_submissions_lock(
        case_dir,
        pre_rubric_snapshot=True,
        sync_case_config=True,
    )
    snap_path = case_dir / "raw-exports-manifest.json"
    snap_path.write_text(json.dumps(snap_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    draw_batch = str(cfg.get("draw_batch") or "").strip()
    season_track = str(cfg.get("season_track") or "official_season_v1")

    staged_paths: list[str] = []

    # 2. 同步对应 runs/<draw_batch>/ 公开复核包至 GitHub 工作树（满足 lock-rubric.yml 原件对账门禁）
    if draw_batch:
        src_run_dir = runs_base / draw_batch
        if season_track != "pilot_calibration_v0" and not (src_run_dir / "selection-report.json").is_file():
            raise FileNotFoundError(
                f"正式场次要求同步抽题报告 runs/{draw_batch}/selection-report.json，但未找到: {src_run_dir}"
            )
        if src_run_dir.is_dir():
            dst_run_dir = github_worktree / "runs" / draw_batch
            dst_run_dir.mkdir(parents=True, exist_ok=True)
            for fname in RUN_BATCH_PUBLIC_FILES:
                sp = src_run_dir / fname
                if sp.is_file():
                    shutil.copy2(sp, dst_run_dir / fname)
                    staged_paths.append(f"runs/{draw_batch}/{fname}")
            for tsr_p in sorted(src_run_dir.glob("*.tsr")):
                shutil.copy2(tsr_p, dst_run_dir / tsr_p.name)
                staged_paths.append(f"runs/{draw_batch}/{tsr_p.name}")
            src_prev = src_run_dir / "previews"
            if src_prev.is_dir():
                dst_prev = dst_run_dir / "previews"
                dst_prev.mkdir(parents=True, exist_ok=True)
                for pp in sorted(src_prev.glob("*.png")):
                    shutil.copy2(pp, dst_prev / pp.name)
                    staged_paths.append(f"runs/{draw_batch}/previews/{pp.name}")

    # 3. 同步 case-config.json 与 input/ 原件至 GitHub 工作树，严格确保远端 submissions/ 此时零成稿
    case_rel = f"cases/{case_dir.name}"
    dst_case_dir = github_worktree / "cases" / case_dir.name
    dst_inp_dir = dst_case_dir / "input"
    if dst_inp_dir.exists():
        shutil.rmtree(dst_inp_dir)
    dst_inp_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(cfg_path, dst_case_dir / "case-config.json")
    staged_paths.append(f"{case_rel}/case-config.json")
    shutil.copy2(snap_path, dst_case_dir / "raw-exports-manifest.json")
    staged_paths.append(f"{case_rel}/raw-exports-manifest.json")

    for fp in sorted((case_dir / "input").rglob("*")):
        if fp.is_file() and not fp.name.startswith((".", "~$")):
            rel_in = fp.relative_to(case_dir / "input")
            out_f = dst_inp_dir / rel_in
            out_f.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(fp, out_f)
            staged_paths.append(f"{case_rel}/input/{rel_in.as_posix()}")

    dst_subs_dir = dst_case_dir / "submissions"
    if dst_subs_dir.exists():
        existing = [p.name for p in dst_subs_dir.rglob("*") if p.is_file() and not p.name.startswith(".")]
        if existing:
            raise RuntimeError(
                f"GitHub 工作树 {dst_subs_dir} 已存在参评文件 {existing}，违反阶段 A 云端盲提表零成稿条件！"
            )

    return {
        "case_rel": case_rel,
        "raw_exports_manifest": str(snap_path),
        "staged_paths": staged_paths,
    }


def stage_phase_b_for_auto_judging(
    *,
    case_dir: Path,
    github_worktree: Path,
) -> dict[str, Any]:
    """将云端回写的锁定评分表同步回 case_dir，校验导出快照无篡改后生成 submissions-lock.json 并拷入 GitHub 工作树。"""
    case_dir = case_dir.resolve()
    github_worktree = github_worktree.resolve()
    case_rel = f"cases/{case_dir.name}"
    dst_case_dir = github_worktree / "cases" / case_dir.name

    for r_fname in ("locked_rubric_v2.json", "locked_rubric_v2.md", "rubric_prelock_commitment.json"):
        gh_f = dst_case_dir / r_fname
        loc_f = case_dir / r_fname
        if gh_f.is_file() and gh_f.resolve() != loc_f.resolve():
            shutil.copy2(gh_f, loc_f)

    lock_doc = build_submissions_lock(case_dir, pre_rubric_snapshot=False)
    lock_path = case_dir / "submissions-lock.json"
    lock_path.write_text(json.dumps(lock_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    verify_res = verify_submissions_lock(case_dir)

    staged_paths: list[str] = []
    if dst_case_dir.resolve() != case_dir.resolve():
        dst_subs = dst_case_dir / "submissions"
        dst_subs.mkdir(parents=True, exist_ok=True)
        for ent in lock_doc.get("entries") or []:
            if ent.get("generation_status") == "completed" and ent.get("submission_file"):
                fn = str(ent["submission_file"])
                shutil.copy2(case_dir / "submissions" / fn, dst_subs / fn)
                staged_paths.append(f"{case_rel}/submissions/{fn}")
        raw_snap = case_dir / "raw-exports-manifest.json"
        if raw_snap.is_file():
            shutil.copy2(raw_snap, dst_case_dir / "raw-exports-manifest.json")
            staged_paths.append(f"{case_rel}/raw-exports-manifest.json")
        shutil.copy2(case_dir / "case-config.json", dst_case_dir / "case-config.json")
        shutil.copy2(lock_path, dst_case_dir / "submissions-lock.json")
    else:
        for ent in lock_doc.get("entries") or []:
            if ent.get("generation_status") == "completed" and ent.get("submission_file"):
                staged_paths.append(f"{case_rel}/submissions/{ent['submission_file']}")
        if (case_dir / "raw-exports-manifest.json").is_file():
            staged_paths.append(f"{case_rel}/raw-exports-manifest.json")
    staged_paths.extend([f"{case_rel}/case-config.json", f"{case_rel}/submissions-lock.json"])

    verify_submissions_lock(dst_case_dir)
    return {
        "case_rel": case_rel,
        "submissions_lock": str(dst_case_dir / "submissions-lock.json"),
        "verified": verify_res,
        "staged_paths": sorted(set(staged_paths)),
    }


def _git_commit_and_push_github(worktree: Path, rel_paths: list[str], msg: str, branch: str = "main") -> str:
    env = _env_with_hb()
    subprocess.run(["git", "add", "--", *rel_paths], cwd=str(worktree), env=env, check=True)
    diff = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=str(worktree), env=env)
    if diff.returncode != 0:
        subprocess.run(["git", "commit", "-m", msg], cwd=str(worktree), env=env, check=True)
    subprocess.run(["git", "push", "origin", f"HEAD:{branch}"], cwd=str(worktree), env=env, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(worktree), env=env, text=True).strip()


def _parse_iso_utc(ts: str) -> datetime | None:
    s = (ts or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _select_new_dispatched_run_id(
    runs: list[dict[str, Any]],
    *,
    existing_ids: set[int],
    dispatched_after_utc: datetime,
) -> str:
    """从 gh run list 结果中精确挑选本次新触发的 Run ID（严格排除触发前已存在的旧场次 Run）。"""
    candidates: list[tuple[datetime, int]] = []
    for r in runs:
        rid_raw = r.get("databaseId")
        if rid_raw is None:
            continue
        rid = int(rid_raw)
        if rid in existing_ids:
            continue
        cdt = _parse_iso_utc(str(r.get("createdAt") or ""))
        if cdt is not None and cdt < dispatched_after_utc:
            continue
        candidates.append((cdt or datetime.now(timezone.utc), rid))
    if not candidates:
        return ""
    candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return str(candidates[0][1])


def _dispatch_and_wait_lock_rubric(repo: str, case_rel: str, branch: str = "main") -> None:
    env = _env_with_hb()
    pre_out = subprocess.check_output(
        [
            "gh",
            "run",
            "list",
            "--repo",
            repo,
            "--workflow",
            "lock-rubric.yml",
            "--limit",
            "20",
            "--json",
            "databaseId,createdAt,status",
        ],
        env=env,
        text=True,
    )
    existing_ids = {int(r["databaseId"]) for r in json.loads(pre_out) if r.get("databaseId") is not None}
    dispatched_after_utc = datetime.now(timezone.utc) - timedelta(seconds=5)

    subprocess.run(
        ["gh", "workflow", "run", "lock-rubric.yml", "--repo", repo, "--ref", branch, "-f", f"case_dir={case_rel}"],
        env=env,
        check=True,
    )
    run_id = ""
    for _ in range(30):
        time.sleep(3)
        out = subprocess.check_output(
            [
                "gh",
                "run",
                "list",
                "--repo",
                repo,
                "--workflow",
                "lock-rubric.yml",
                "--limit",
                "10",
                "--json",
                "databaseId,createdAt,status",
            ],
            env=env,
            text=True,
        )
        runs = json.loads(out)
        run_id = _select_new_dispatched_run_id(
            runs,
            existing_ids=existing_ids,
            dispatched_after_utc=dispatched_after_utc,
        )
        if run_id:
            break
    if not run_id:
        raise RuntimeError(
            f"未查询到刚触发的新 lock-rubric.yml 运行实例 (after {dispatched_after_utc.isoformat()}, excluded {len(existing_ids)} prior runs)"
        )
    subprocess.run(["gh", "run", "watch", run_id, "--repo", repo, "--exit-status"], env=env, check=True)


def main() -> None:
    ap = argparse.ArgumentParser(description="BidBench v2.0 两阶段揭题锁表与交卷自动开评编排器")
    ap.add_argument("--case-dir", type=Path, required=True, help="本地场次目录 cases/M001_...")
    ap.add_argument("--github-worktree", type=Path, required=True, help="公开 GitHub 仓库本地克隆目录")
    ap.add_argument("--runs-root", type=Path, default=None, help="本地 runs/ 根目录（默认与 cases/ 同级）")
    ap.add_argument("--repo", default="wangxiaoshao1998-hue/bidbench", help="公开 GitHub 仓库 owner/name")
    ap.add_argument("--branch", default="main")
    ap.add_argument("--phase", choices=["all", "stage-a", "stage-b"], default="all")
    ap.add_argument("--cnb-reveal", action="store_true", help="阶段 A 同步执行 CNB run_daily_draw.py --reveal-only 揭题")
    ap.add_argument("--dry-run", action="store_true", help="仅执行本地工作树暂存与锁文件校验，不联网推送")
    args = ap.parse_args()

    env = _env_with_hb()
    if args.phase in {"all", "stage-a"}:
        res_a = stage_phase_a_for_rubric_lock(
            case_dir=args.case_dir,
            github_worktree=args.github_worktree,
            runs_root=args.runs_root,
        )
        print("[PHASE-A STAGED]", json.dumps(res_a, ensure_ascii=False, indent=2))
        if not args.dry_run:
            if args.cnb_reveal:
                cfg_a = json.loads((args.case_dir.resolve() / "case-config.json").read_text(encoding="utf-8"))
                dbatch = str(cfg_a.get("draw_batch") or "").strip()
                runs_base = (args.runs_root or (args.case_dir.resolve().parents[1] / "runs")).resolve()
                draw_script = REPO_ROOT / "sampling" / "run_daily_draw.py"
                if dbatch and draw_script.is_file():
                    subprocess.run(
                        [sys.executable, str(draw_script), "--reveal-only", "--out-dir", str(runs_base / dbatch)],
                        env=env,
                        check=True,
                    )
            sha_a = _git_commit_and_push_github(
                args.github_worktree,
                res_a["staged_paths"],
                f"feat(case-reveal): publish draw report, prelock export manifest & tender input for {res_a['case_rel']}",
                branch=args.branch,
            )
            # 若当期开奖前封存 Issue 建立在 GitHub 公开仓库上，自动在原封存 Issue 下追加带本次揭题 Commit 链接的明文公示评论
            try:
                cfg_rev = json.loads((args.case_dir.resolve() / "case-config.json").read_text(encoding="utf-8"))
                dbatch_rev = str(cfg_rev.get("draw_batch") or "").strip()
                runs_base_rev = (args.runs_root or (args.case_dir.resolve().parents[1] / "runs")).resolve()
                iss_p = runs_base_rev / dbatch_rev / "cnb-issue.json" if dbatch_rev else None
                if iss_p and iss_p.is_file():
                    iss_obj = json.loads(iss_p.read_text(encoding="utf-8"))
                    if str(iss_obj.get("platform") or "").lower() == "github" and iss_obj.get("issue_number"):
                        sys.path.insert(0, str(REPO_ROOT / "sampling"))
                        from timestamp_proof import post_github_result_comment  # type: ignore

                        beacon_obj = json.loads((runs_base_rev / dbatch_rev / "beacon.json").read_text(encoding="utf-8"))
                        rep_obj = json.loads((runs_base_rev / dbatch_rev / "selection-report.json").read_text(encoding="utf-8"))
                        post_github_result_comment(
                            github_repo=str(iss_obj.get("repo") or args.repo),
                            issue_number=iss_obj["issue_number"],
                            beacon=beacon_obj,
                            report=rep_obj,
                            final_git_sha=sha_a,
                        )
            except Exception as exc_gh_c:
                print(f"[WARN] GitHub 开奖前封存 Issue 揭题评论追加跳过: {exc_gh_c}", file=sys.stderr)
            print(f"[PHASE-A PUSHED] commit={sha_a} -> dispatching lock-rubric.yml ...")
            _dispatch_and_wait_lock_rubric(args.repo, res_a["case_rel"], branch=args.branch)
            subprocess.run(
                ["git", "pull", "--rebase", "origin", args.branch],
                cwd=str(args.github_worktree.resolve()),
                env=env,
                check=True,
            )

    if args.phase in {"all", "stage-b"}:
        res_b = stage_phase_b_for_auto_judging(
            case_dir=args.case_dir,
            github_worktree=args.github_worktree,
        )
        print("[PHASE-B STAGED]", json.dumps(res_b, ensure_ascii=False, indent=2))
        if not args.dry_run:
            sha_b = _git_commit_and_push_github(
                args.github_worktree,
                res_b["staged_paths"],
                f"feat(submissions-lock): seal verified submissions for {res_b['case_rel']}",
                branch=args.branch,
            )
            print(f"[PHASE-B PUSHED] commit={sha_b} (judge.yml triggered automatically via on:push)")


if __name__ == "__main__":
    main()
