#!/usr/bin/env python3
"""BidBench v2 评标结果核验归档与排行榜快照自动联动发布器（publish_verified_run.py）。

职责：
1. 强制前置执行 `verify_run_bundle.py`（零信任六重硬门禁）与 `codex_sub_helper.scrub_check_directory`（零凭证泄漏门禁）；
2. 将核验通过的本场公开档案持久化归档至 `cases/<case_dir>/judge_v2_official/`：
   - `start-anchor.json`（若存在）
   - `final_summary.json`
   - `final_anonymous_report.md`
   - `final_unblinded_calibration_report.md`
   - `stage1_locked_rubric.json` & `stage1_locked_rubric.md`
3. 同步更新 `cases/<case_dir>/judge_runs/v2_<vendor_id>/scorecard.json`（自动清理旧版同场 official 评分目录避免重复冲突），
   并调用 `scoring/aggregate_leaderboard.py` 重算生成最新 `scoring/leaderboard_snapshot.json`。
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

SAFE_VENDOR_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scoring.agent_judge.codex_sub_helper import scrub_check_directory  # noqa: E402
from scoring.agent_judge.verify_run_bundle import verify_bundle  # noqa: E402


def _is_idempotent_same_signed_run(existing_summary: dict, new_summary: dict) -> bool:
    return (
        existing_summary.get("schema") == "bidbench.agent_judge.v2.hardened"
        and new_summary.get("schema") == "bidbench.agent_judge.v2.hardened"
        and bool(existing_summary.get("blind_key_commitment_sha256"))
        and existing_summary.get("blind_key_commitment_sha256") == new_summary.get("blind_key_commitment_sha256")
        and existing_summary.get("scoreboard") == new_summary.get("scoreboard")
        and existing_summary.get("failed_contestants", []) == new_summary.get("failed_contestants", [])
    )


def publish_run(
    *,
    case_dir: Path,
    out_dir: Path,
    cases_root: Path,
    leaderboard_out: Path | None,
    min_quote_hit_rate: float = 90.0,
    amend_issue: int | None = None,
    amend_reason: str | None = None,
) -> None:
    print(f"[Publish 1/4] 正在对评标产物执行零信任离线硬核验（含跨场防掉包对账）与凭证防泄漏扫描: {out_dir}")
    verify_bundle(out_dir, min_quote_hit_rate=min_quote_hit_rate, case_dir=case_dir)
    scrub_check_directory(out_dir)

    summary_data = json.loads((out_dir / "final_summary.json").read_text(encoding="utf-8"))
    archive_dir = case_dir / "judge_v2_official"
    existing_summary_path = archive_dir / "final_summary.json"
    clean_amend_reason = (amend_reason or "").strip()

    # v2.0 核心铁律：首次有效完赛成绩自动锁定入榜，物理禁止后续重跑静默覆盖！
    if existing_summary_path.is_file():
        existing_summary = json.loads(existing_summary_path.read_text(encoding="utf-8"))
        if existing_summary.get("schema") == "bidbench.agent_judge.v2.hardened":
            if _is_idempotent_same_signed_run(existing_summary, summary_data):
                print("[Publish] 检测到同一份已签名正式成绩幂等重发（仅重试归档/榜单同步），放行。")
            else:
                if amend_issue is None or int(amend_issue) < 1 or not clean_amend_reason:
                    raise RuntimeError(
                        f"[首轮有效成绩防覆盖锁阻断] 场次 {case_dir.name} 已存在首轮有效正式成绩 "
                        f"(commitment={existing_summary.get('blind_key_commitment_sha256')})，物理禁止重跑替换！"
                        "如系经核实的客观事实或算术错误更正，必须传入公开异议单号 --amend-issue (>=1) 与 --amend-reason。"
                    )
                if summary_data.get("schema") != "bidbench.agent_judge.v2.hardened":
                    raise RuntimeError("已完赛正式场次的异议更正结果必须为有效完赛 (bidbench.agent_judge.v2.hardened)！")
                orig_backup_dir = case_dir / "judge_v2_original_first_run"
                if not orig_backup_dir.exists():
                    shutil.copytree(archive_dir, orig_backup_dir)
                hist_path = case_dir / "amendment_history.json"
                hist_list = json.loads(hist_path.read_text(encoding="utf-8")) if hist_path.is_file() else []
                hist_list.append(
                    {
                        "amended_at_utc": datetime.now(timezone.utc).isoformat(),
                        "amend_issue": int(amend_issue),
                        "amend_reason": clean_amend_reason,
                        "previous_commitment_sha256": existing_summary.get("blind_key_commitment_sha256"),
                        "previous_scoreboard": existing_summary.get("scoreboard"),
                        "new_commitment_sha256": summary_data.get("blind_key_commitment_sha256"),
                        "new_scoreboard": summary_data.get("scoreboard"),
                    }
                )
                hist_path.write_text(json.dumps(hist_list, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                print(
                    f"[Publish Amendment] 已按公开异议 #{amend_issue} 永久备份首轮原成绩至 {orig_backup_dir.name} 并追加更正记录。"
                )

    if summary_data.get("schema") == "bidbench.agent_judge.v2.halted":
        halted_dir = case_dir / "judge_v2_halted"
        if halted_dir.exists():
            shutil.rmtree(halted_dir)
        halted_dir.mkdir(parents=True, exist_ok=True)
        for fname in ("start-anchor.json", "final_summary.json"):
            src = out_dir / fname
            if src.exists():
                shutil.copy2(src, halted_dir / fname)
        scrub_check_directory(halted_dir)
        print("[PUBLISH HALTED] 已归档第五.2条材料不足熔断记录至 judge_v2_halted（不建 judge_v2_official、不触碰正式排行榜）。")
        return

    if archive_dir.exists():
        shutil.rmtree(archive_dir)
    archive_dir.mkdir(parents=True, exist_ok=True)

    print(f"[Publish 2/4] 正在将公开报告与核验摘要持久化写入: {archive_dir}")
    for fname in (
        "start-anchor.json",
        "final_summary.json",
        "final_anonymous_report.md",
        "final_unblinded_calibration_report.md",
    ):
        src = out_dir / fname
        if src.exists():
            shutil.copy2(src, archive_dir / fname)

    for s1_name in ("stage1_locked_rubric.json", "stage1_locked_rubric.md"):
        src = out_dir / "stage_outputs" / s1_name
        if src.exists():
            shutil.copy2(src, archive_dir / s1_name)

    # 同步写入标准 judge_runs/v2_<vendor_id>/scorecard.json 供 aggregate_leaderboard.py 唯一真源汇总
    jroot = case_dir / "judge_runs"
    jroot.mkdir(parents=True, exist_ok=True)
    # 清理同场旧 official 目录，避免 aggregate_leaderboard.py 报重复 official 冲突
    for old_d in sorted(jroot.iterdir()):
        if not old_d.is_dir():
            continue
        sc_old = old_d / "scorecard.json"
        mf_old = old_d / "manifest.json"
        is_old_off = False
        if mf_old.exists():
            try:
                is_old_off = json.loads(mf_old.read_text(encoding="utf-8")).get("run_tag") == "official"
            except Exception:
                pass
        if not is_old_off and sc_old.exists():
            try:
                is_old_off = json.loads(sc_old.read_text(encoding="utf-8")).get("run_tag") == "official"
            except Exception:
                pass
        if is_old_off or old_d.name.startswith("v2_"):
            shutil.rmtree(old_d)

    sc_src_dir = out_dir / "contestant_scorecards"
    if not sc_src_dir.is_dir():
        raise FileNotFoundError(f"缺少已核验的评分卡目录: {sc_src_dir}")
    expected_vids = {
        str(r["vendor_id"]) for r in summary_data.get("scoreboard", []) if r.get("vendor_id")
    } | {
        str(fe["vendor_id"]) for fe in summary_data.get("failed_contestants", []) if fe.get("vendor_id")
    }
    copied_cnt = 0
    seen_vids: set[str] = set()
    for sc_file in sorted(sc_src_dir.glob("*_scorecard.json")):
        sdata = json.loads(sc_file.read_text(encoding="utf-8"))
        vid = str(sdata.get("vendor_id") or "").strip()
        if not SAFE_VENDOR_ID_RE.match(vid):
            raise ValueError(f"非法 vendor_id 路径字符 ({sc_file.name}): {vid!r}")
        if vid not in expected_vids or vid in seen_vids:
            raise RuntimeError(f"发现未在 final_summary.json 登记或重复的异常评分卡: {sc_file.name} (vendor_id={vid})")
        seen_vids.add(vid)
        v_dir = jroot / f"v2_{vid}"
        v_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sc_file, v_dir / "scorecard.json")
        copied_cnt += 1
    if seen_vids != expected_vids:
        raise RuntimeError(f"发布的评分卡厂商集合 {sorted(seen_vids)} 与 final_summary {sorted(expected_vids)} 不一致！")
    print(f"[Publish 3/4] 已同步写入 {copied_cnt} 份标准厂商 scorecard.json 至 {jroot}")

    scrub_check_directory(archive_dir)
    scrub_check_directory(jroot)

    if leaderboard_out is not None:
        print(f"[Publish 4/4] 正在重新汇总全局排行榜快照: {leaderboard_out}")
        agg_script = REPO_ROOT / "scoring" / "aggregate_leaderboard.py"
        subprocess.run(
            [
                sys.executable,
                str(agg_script),
                "--cases-root",
                str(cases_root),
                "--out",
                str(leaderboard_out),
            ],
            cwd=str(REPO_ROOT),
            check=True,
        )
    print("[PUBLISH COMPLETE] 本场评标归档与榜单快照同步完成！")


def main() -> None:
    ap = argparse.ArgumentParser(description="BidBench v2 评标结果核验归档与排行榜更新脚本")
    ap.add_argument("--case-dir", required=True, help="单场题目目录（如 cases/M001_...）")
    ap.add_argument("--out-dir", required=True, help="orchestrator.py 输出目录")
    ap.add_argument("--cases-root", default=str(REPO_ROOT / "cases"), help="cases 根目录")
    ap.add_argument(
        "--leaderboard-out",
        default=str(REPO_ROOT / "scoring" / "leaderboard_snapshot.json"),
        help="排行榜快照输出路径（传空字符串则跳过汇总）",
    )
    ap.add_argument("--min-quote-hit-rate", type=float, default=90.0, help="严格引文命中率硬门禁")
    ap.add_argument("--amend-issue", type=int, default=None, help="公开异议更正 Issue 编号（无此参数物理禁止覆盖首轮有效成绩）")
    ap.add_argument("--amend-reason", default="", help="公开异议核实依据与更正说明")
    args = ap.parse_args()

    lb_out = Path(args.leaderboard_out).resolve() if args.leaderboard_out.strip() else None
    publish_run(
        case_dir=Path(args.case_dir).resolve(),
        out_dir=Path(args.out_dir).resolve(),
        cases_root=Path(args.cases_root).resolve(),
        leaderboard_out=lb_out,
        min_quote_hit_rate=args.min_quote_hit_rate,
        amend_issue=args.amend_issue,
        amend_reason=args.amend_reason,
    )


if __name__ == "__main__":
    main()
