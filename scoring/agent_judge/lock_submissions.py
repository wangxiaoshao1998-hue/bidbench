#!/usr/bin/env python3
"""BidBench v2 参评标书原件交卷锁证与双向完整性门禁工具（lock_submissions.py）。

职责：
1. 生成模式（默认）：在 5 家软件录屏导出原始 .docx 后，严格对照 case-config.json 1:1 参评名单，
   核验赛前锁定评分表（locked_rubric_v2.json + rubric_prelock_commitment.json）、招标文件包（input/）
   与全部 completed 参评原件的真实性（拒绝 0 字节、拒绝 <1KB Git LFS 指针文件、核验 OpenXML 结构），
   计算字节数、SHA-256、中文字数与表格数，连同测前/测后余额与全程录屏哈希一并写入 submissions-lock.json；
2. 核验模式（--verify-only）：供 GitHub Actions judge.yml (Lock 1) 与离线审计调用，任何参评名单缺失、
   LFS 指针未拉取、字节数/SHA-256 篡改或赛前评分表指纹失配均立即报错阻断。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scoring.doc_parser import (  # noqa: E402
    compute_tender_bundle_sha256 as _shared_tender_bundle_sha256,
    is_git_lfs_pointer as is_lfs_pointer,
    sha256_file,
)

W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
CN_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
OFFICIAL_REQUIRED_VENDOR_IDS = {"xique", "lianqi", "taitoubiao", "xiaoxiao", "zblh"}
AFFILIATED_ORGANIZER_VENDOR_ID = "xique"
PRODUCT_ZERO_SCORE_STATUSES = {"failed", "error", "timeout"}
NON_AFFILIATED_NOSCORE_STATUSES = {"operator_error", "refused", "access_restricted"}
ALL_NON_COMPLETED_STATUSES = PRODUCT_ZERO_SCORE_STATUSES | NON_AFFILIATED_NOSCORE_STATUSES
FORBIDDEN_OPERATOR_EXCUSE_RE = re.compile(r"(?:欠费|余额不足|未充值|积分不足|字数不足|未登录|掉线|登录过期|cookie失效)", re.I)


def validate_non_completed_attribution(pid: str, status: str, failure_reason: str, *, is_pilot: bool = False) -> None:
    """v2.0 未交卷归因硬门禁：
    1. 主办方控股关联产品 xique 未交出有效文稿一律记 0.0 分（物理禁止使用 operator_error / refused / access_restricted 免责）；
    2. 账号欠费与未登录须在开奖前直播自检中排除，严禁对任何厂商列入 operator_error 免责事由；
    3. 所有非 completed 状态在正式赛均须附非空 failure_reason 证据说明。
    """
    if status not in ALL_NON_COMPLETED_STATUSES:
        raise RuntimeError(f"参评方 {pid} generation_status 非法: {status}")
    if pid == AFFILIATED_ORGANIZER_VENDOR_ID and status in NON_AFFILIATED_NOSCORE_STATUSES:
        raise RuntimeError(
            f"[利益冲突防弃权门禁] 参评方 {pid} 为主办方控股关联产品，未按时交出有效文稿无论何种原因一律按 0.0 分计，"
            f"物理禁止使用 '{status}' 无分免责档！"
        )
    clean_reason = (failure_reason or "").strip()
    if not clean_reason and not is_pilot:
        raise RuntimeError(f"参评方 {pid} 状态为 {status}，必须在 case-config.json 注明 failure_reason（附录屏/截图依据）")
    if status == "operator_error" and FORBIDDEN_OPERATOR_EXCUSE_RE.search(clean_reason):
        raise RuntimeError(
            f"[开奖前自检硬门禁] 参评方 {pid} 的 operator_error 事由 ('{clean_reason}') 涉及欠费或未登录；"
            "欠费与未登录须在开奖前排除，严禁在开奖出题后作为免责原因拿掉该场成绩！"
        )


def compute_tender_bundle_sha256(input_dir: Path, _cfg: dict[str, Any] | None = None) -> str:
    """严格对整个 input/ 目录全部招标文件（含主文件、更正/澄清与全部附件）按唯一公共算法计算聚合哈希，严禁仅验单文件漏验附件。"""
    combined_sha, _ = _shared_tender_bundle_sha256(input_dir)
    return combined_sha


def inspect_docx_stats(docx_path: Path) -> tuple[int, int]:
    if not docx_path.is_file():
        raise FileNotFoundError(f"参评标书文件不存在: {docx_path}")
    if is_lfs_pointer(docx_path):
        raise RuntimeError(f"参评标书仅为未拉取的 Git LFS 指针文件 (<1KB): {docx_path}")
    sz = docx_path.stat().st_size
    if sz < 1024:
        raise RuntimeError(f"参评标书体积异常 (<1KB，字节数={sz}): {docx_path}")
    try:
        with zipfile.ZipFile(docx_path, "r") as zf:
            if "word/document.xml" not in zf.namelist():
                raise RuntimeError(f"非法 .docx 结构（缺少 word/document.xml）: {docx_path}")
            root = ET.fromstring(zf.read("word/document.xml"))
    except zipfile.BadZipFile as exc:
        raise RuntimeError(f"参评标书不是合法的 OpenXML ZIP 文档: {docx_path}") from exc

    all_text = "".join(t.text for t in root.iter(f"{W_NS}t") if t.text)
    cn_chars = len(CN_CHAR_RE.findall(all_text))
    tbl_count = sum(1 for _ in root.iter(f"{W_NS}tbl"))
    return cn_chars, tbl_count


def build_submissions_lock(
    case_dir: Path,
    *,
    allow_pilot: bool = False,
    pre_rubric_snapshot: bool = False,
    recording_paths: list[Path] | None = None,
    sync_case_config: bool = False,
) -> dict[str, Any]:
    case_dir = case_dir.resolve()
    cfg_path = case_dir / "case-config.json"
    if not cfg_path.is_file():
        raise FileNotFoundError(f"缺少 case-config.json: {cfg_path}")
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    season_track = str(cfg.get("season_track") or "official_season_v1")
    is_pilot = season_track == "pilot_calibration_v0" or allow_pilot

    rubric_path = case_dir / "locked_rubric_v2.json"
    commit_path = case_dir / "rubric_prelock_commitment.json"
    if not is_pilot:
        if cfg.get("match_seq") is None or int(cfg["match_seq"]) < 1:
            raise RuntimeError(f"正式赛季场次 ({case_dir.name}) case-config.json 必须包含正整数 match_seq (>= 1)！")
        recheck_p = case_dir / "evidence" / "preflight_recheck.json"
        if not recheck_p.is_file() or not json.loads(recheck_p.read_text(encoding="utf-8")).get("recheck_signed_off"):
            raise RuntimeError(
                f"正式赛季场次 ({case_dir.name}) 缺少已签收的发车前独立盲审与后置历史差异核验凭证 ({recheck_p})！"
            )
        if not pre_rubric_snapshot and (not rubric_path.is_file() or not commit_path.is_file()):
            raise RuntimeError(
                f"正式赛季场次 ({case_dir.name}) 生成最终 submissions-lock.json 前必须先完成云端锁表 "
                "（缺少 locked_rubric_v2.json 或 rubric_prelock_commitment.json；若在 5 家刚导出 .docx 准备揭题锁表时先打原件快照，请加 --pre-rubric-snapshot）！"
            )

    tender_sha = compute_tender_bundle_sha256(case_dir / "input", cfg)
    if cfg.get("tender_sha256") and cfg["tender_sha256"] != tender_sha:
        raise RuntimeError(
            f"招标原件哈希与 case-config.json 记录不一致: {tender_sha} != {cfg['tender_sha256']}"
        )

    rubric_sha = sha256_file(rubric_path) if rubric_path.is_file() else ""
    commit_sha = sha256_file(commit_path) if commit_path.is_file() else ""
    if commit_path.is_file():
        pre_c = json.loads(commit_path.read_text(encoding="utf-8"))
        if pre_c.get("locked_rubric_sha256") and pre_c["locked_rubric_sha256"] != rubric_sha:
            raise RuntimeError(
                f"locked_rubric_v2.json 哈希与赛前承诺不一致: {rubric_sha} != {pre_c['locked_rubric_sha256']}"
            )

    contestants = cfg.get("contestants") or cfg.get("products") or []
    if not contestants:
        raise RuntimeError(f"case-config.json 未定义任何参评软件 (contestants): {cfg_path}")

    seen_ids: set[str] = set()
    entries: list[dict[str, Any]] = []
    subs_dir = case_dir / "submissions"
    for prod in sorted(contestants, key=lambda x: str(x.get("id") or x.get("name") or "")):
        pid = str(prod.get("id") or prod.get("name") or "").strip()
        if not pid or pid in seen_ids:
            raise RuntimeError(f"case-config.json 参评 ID 为空或重复: '{pid}'")
        seen_ids.add(pid)
        pname = str(prod.get("display_name") or prod.get("name") or pid)
        status = str(prod.get("generation_status") or "completed")
        fname = str(prod.get("submission_file") or "")
        b_before = str(prod.get("balance_before") or "").strip()
        b_after = str(prod.get("balance_after") or "").strip()

        if status == "completed":
            if not fname:
                raise RuntimeError(f"参评方 {pid} 状态为 completed 但缺少 submission_file")
            fpath = subs_dir / fname
            cn_cnt, tbl_cnt = inspect_docx_stats(fpath)
            f_sha = sha256_file(fpath)
            f_sz = fpath.stat().st_size
            if prod.get("submission_sha256") and not sync_case_config and prod["submission_sha256"] != f_sha:
                raise RuntimeError(
                    f"参评方 {pid} ({fname}) 哈希与 case-config.json 记录不一致: {f_sha} != {prod['submission_sha256']}"
                )
            if sync_case_config:
                prod["submission_sha256"] = f_sha
            ent: dict[str, Any] = {
                "id": pid,
                "display_name": pname,
                "generation_status": "completed",
                "has_formal_score": True,
                "submission_file": fname,
                "byte_size": f_sz,
                "sha256": f_sha,
                "chinese_char_count": cn_cnt,
                "table_count": tbl_cnt,
            }
        elif status in ALL_NON_COMPLETED_STATUSES:
            fail_reason = str(prod.get("failure_reason") or "").strip()
            validate_non_completed_attribution(pid, status, fail_reason, is_pilot=is_pilot)
            ent = {
                "id": pid,
                "display_name": pname,
                "generation_status": status,
                "has_formal_score": status in PRODUCT_ZERO_SCORE_STATUSES,
                "submission_file": fname,
                "byte_size": 0,
                "sha256": None,
                "chinese_char_count": 0,
                "table_count": 0,
                "failure_reason": fail_reason,
            }
        else:
            raise RuntimeError(f"参评方 {pid} generation_status 非法: {status}")

        if b_before:
            ent["balance_before"] = b_before
        if b_after:
            ent["balance_after"] = b_after
        if prod.get("task_id"):
            ent["task_id"] = str(prod["task_id"])
        if prod.get("task_accepted_at_utc"):
            ent["task_accepted_at_utc"] = str(prod["task_accepted_at_utc"])
        if prod.get("input_attachments"):
            ent["input_attachments"] = list(prod["input_attachments"])

        if prod.get("recharge_note"):
            ent["recharge_note"] = str(prod["recharge_note"])
        if prod.get("in_match_recharge_note"):
            ent["in_match_recharge_note"] = str(prod["in_match_recharge_note"])
        entries.append(ent)

    if not is_pilot and seen_ids != OFFICIAL_REQUIRED_VENDOR_IDS:
        raise RuntimeError(
            f"正式赛季场次 ({case_dir.name}) 参评名单必须严格覆盖 SPEC_CONTRACT.md 全部 5 家标准产品 "
            f"{sorted(OFFICIAL_REQUIRED_VENDOR_IDS)}，当前为 {sorted(seen_ids)}！"
        )

    rec_files = list(recording_paths or [])
    if not rec_files and (case_dir / "videos").is_dir():
        rec_files = sorted(
            p for p in (case_dir / "videos").iterdir() if p.is_file() and p.suffix.lower() in {".mp4", ".mkv", ".mov"} and not is_lfs_pointer(p)
        )
    recordings = [
        {"file_name": rp.name, "byte_size": rp.stat().st_size, "sha256": sha256_file(rp)}
        for rp in rec_files
        if rp.is_file()
    ]

    raw_snap_path = case_dir / "raw-exports-manifest.json"
    if not pre_rubric_snapshot and raw_snap_path.is_file():
        raw_snap = json.loads(raw_snap_path.read_text(encoding="utf-8"))
        if raw_snap.get("case_id") != cfg.get("case_id"):
            raise RuntimeError("raw-exports-manifest.json case_id 与 case-config.json 不符！")
        if raw_snap.get("tender_sha256") and raw_snap["tender_sha256"] != tender_sha:
            raise RuntimeError("招标文件包哈希在导出快照与正式交卷锁之间发生篡改！")
        snap_by_id = {str(e.get("id")): e for e in (raw_snap.get("entries") or [])}
        cur_by_id = {str(e.get("id")): e for e in entries}
        if set(snap_by_id.keys()) != set(cur_by_id.keys()):
            raise RuntimeError("正式交卷名单与导出即时快照 raw-exports-manifest.json 不一致！")
        for pid_s, s_ent in snap_by_id.items():
            c_ent = cur_by_id[pid_s]
            for k_cmp in ("generation_status", "submission_file", "byte_size", "sha256"):
                if s_ent.get(k_cmp) != c_ent.get(k_cmp):
                    raise RuntimeError(
                        f"[防锁表后换卷拦截] 参评方 {pid_s} 字段 {k_cmp} 与云端锁表前导出的即时快照不符: "
                        f"当前={c_ent.get(k_cmp)} != 快照={s_ent.get(k_cmp)}"
                    )

    lock_doc: dict[str, Any] = {
        "schema": "bidbench.raw_exports_snapshot.v2" if pre_rubric_snapshot else "bidbench.submissions_lock.v2",
        "case_id": cfg["case_id"],
        "match_seq": cfg.get("match_seq"),
        "tender_sha256": tender_sha,
        "rubric_sha256": "" if pre_rubric_snapshot else rubric_sha,
        "rubric_commitment_sha256": "" if pre_rubric_snapshot else commit_sha,
        "sealed_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "min_generation_start_utc": cfg.get("min_generation_start_utc"),
        "entries": entries,
    }
    if not pre_rubric_snapshot and raw_snap_path.is_file():
        lock_doc["raw_exports_manifest_sha256"] = sha256_file(raw_snap_path)
    if recordings:
        lock_doc["recordings"] = recordings

    if sync_case_config:
        cfg["tender_sha256"] = tender_sha
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return lock_doc


def verify_submissions_lock(case_dir: Path, *, allow_pilot: bool = False) -> dict[str, Any]:
    case_dir = case_dir.resolve()
    cfg_path = case_dir / "case-config.json"
    if not cfg_path.is_file():
        raise FileNotFoundError(f"缺少 case-config.json: {cfg_path}")
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    season_track = str(cfg.get("season_track") or "official_season_v1")
    is_pilot = season_track == "pilot_calibration_v0" or allow_pilot

    lock_path = case_dir / "submissions-lock.json"
    if not lock_path.is_file():
        if is_pilot:
            return {"verified": True, "pilot_unlocked": True}
        raise RuntimeError(f"正式赛季场次缺少 submissions-lock.json: {lock_path}")

    lock_doc = json.loads(lock_path.read_text(encoding="utf-8"))
    if lock_doc.get("case_id") != cfg.get("case_id"):
        raise RuntimeError(
            f"submissions-lock.json case_id ({lock_doc.get('case_id')}) != case-config.json ({cfg.get('case_id')})"
        )

    tender_sha = compute_tender_bundle_sha256(case_dir / "input", cfg)
    if lock_doc.get("tender_sha256") and lock_doc["tender_sha256"] != tender_sha:
        raise RuntimeError(
            f"招标原件哈希与 submissions-lock.json 不一致: {tender_sha} != {lock_doc['tender_sha256']}"
        )

    rubric_path = case_dir / "locked_rubric_v2.json"
    commit_path = case_dir / "rubric_prelock_commitment.json"
    if not is_pilot:
        if cfg.get("match_seq") is None or int(cfg["match_seq"]) < 1:
            raise RuntimeError(f"正式赛季场次缺少合法正整数 match_seq: {cfg_path}")
        if lock_doc.get("match_seq") != cfg.get("match_seq"):
            raise RuntimeError(
                f"submissions-lock.json match_seq ({lock_doc.get('match_seq')}) != case-config.json ({cfg.get('match_seq')})"
            )
        if not rubric_path.is_file() or not commit_path.is_file():
            raise RuntimeError(
                f"正式赛季场次缺少赛前锁定评分表凭证 (locked_rubric_v2.json / rubric_prelock_commitment.json): {case_dir}"
            )
    if rubric_path.is_file() and lock_doc.get("rubric_sha256"):
        actual_rub_sha = sha256_file(rubric_path)
        if actual_rub_sha != lock_doc["rubric_sha256"]:
            raise RuntimeError(
                f"locked_rubric_v2.json 已被篡改: 当前哈希 {actual_rub_sha} != submissions-lock 记录 {lock_doc['rubric_sha256']}"
            )
    if commit_path.is_file():
        pre_c = json.loads(commit_path.read_text(encoding="utf-8"))
        if rubric_path.is_file() and pre_c.get("locked_rubric_sha256") != sha256_file(rubric_path):
            raise RuntimeError("locked_rubric_v2.json 哈希与 rubric_prelock_commitment.json 不一致！")
        if lock_doc.get("rubric_commitment_sha256") and sha256_file(commit_path) != lock_doc["rubric_commitment_sha256"]:
            raise RuntimeError("rubric_prelock_commitment.json 哈希与 submissions-lock.json 不一致！")

    contestants = cfg.get("contestants") or cfg.get("products") or []
    cfg_by_id = {str(c.get("id") or c.get("name")): c for c in contestants}
    lock_entries = lock_doc.get("entries") or []
    lock_by_id = {str(e.get("id") or e.get("vendor_id")): e for e in lock_entries}

    if len(cfg_by_id) != len(contestants) or len(lock_by_id) != len(lock_entries):
        raise RuntimeError("case-config.json 或 submissions-lock.json 存在重复参评 ID！")
    if set(cfg_by_id.keys()) != set(lock_by_id.keys()):
        raise RuntimeError(
            f"submissions-lock.json 与 case-config.json 参评名单不满足 1:1 双射: "
            f"lock={sorted(lock_by_id.keys())} vs cfg={sorted(cfg_by_id.keys())}"
        )
    if not is_pilot and set(lock_by_id.keys()) != OFFICIAL_REQUIRED_VENDOR_IDS:
        raise RuntimeError(
            f"正式赛季场次参评名单必须严格覆盖全部 5 家标准产品 {sorted(OFFICIAL_REQUIRED_VENDOR_IDS)}，"
            f"当前为 {sorted(lock_by_id.keys())}！"
        )

    completed_cnt = 0
    subs_dir = case_dir / "submissions"
    for pid, ent in sorted(lock_by_id.items()):
        c_obj = cfg_by_id[pid]
        st = str(ent.get("generation_status") or "completed")
        cfg_st = str(c_obj.get("generation_status") or "completed")
        if st != cfg_st:
            raise RuntimeError(f"参评方 {pid} generation_status 不一致: lock={st} vs cfg={cfg_st}")
        if st != "completed":
            validate_non_completed_attribution(
                pid,
                st,
                str(ent.get("failure_reason") or c_obj.get("failure_reason") or ""),
                is_pilot=is_pilot,
            )
        if st == "completed":
            completed_cnt += 1
            fname = str(ent.get("submission_file") or "")
            if fname != str(c_obj.get("submission_file") or ""):
                raise RuntimeError(f"参评方 {pid} submission_file 不一致: {fname} vs {c_obj.get('submission_file')}")
            fp = subs_dir / fname
            inspect_docx_stats(fp)
            actual_sz = fp.stat().st_size
            if ent.get("byte_size") is not None and int(ent["byte_size"]) != actual_sz:
                raise RuntimeError(
                    f"参评方 {pid} ({fname}) 字节数不匹配: 实际 {actual_sz} != lock 记录 {ent['byte_size']}"
                )
            actual_sha = sha256_file(fp)
            if actual_sha != ent.get("sha256"):
                raise RuntimeError(
                    f"参评方 {pid} ({fname}) SHA-256 校验失败: 实际 {actual_sha} != lock 记录 {ent.get('sha256')}"
                )
            if c_obj.get("submission_sha256") and c_obj["submission_sha256"] != actual_sha:
                raise RuntimeError(
                    f"参评方 {pid} ({fname}) SHA-256 与 case-config.json 记录不一致！"
                )

    if completed_cnt < 1:
        raise RuntimeError("没有任何一家参评软件成功导出有效 .docx (completed_cnt == 0)！")

    raw_snap_path = case_dir / "raw-exports-manifest.json"
    if raw_snap_path.is_file():
        if lock_doc.get("raw_exports_manifest_sha256") and sha256_file(raw_snap_path) != lock_doc["raw_exports_manifest_sha256"]:
            raise RuntimeError("raw-exports-manifest.json 已被篡改，与 submissions-lock.json 记录的快照哈希不符！")
        raw_snap = json.loads(raw_snap_path.read_text(encoding="utf-8"))
        snap_by_id = {str(e.get("id")): e for e in (raw_snap.get("entries") or [])}
        if set(snap_by_id.keys()) != set(lock_by_id.keys()):
            raise RuntimeError("raw-exports-manifest.json 与 submissions-lock.json 参评名单不一致！")
        for pid_s, s_ent in snap_by_id.items():
            l_ent = lock_by_id[pid_s]
            for k_cmp in ("generation_status", "submission_file", "byte_size", "sha256"):
                if s_ent.get(k_cmp) != l_ent.get(k_cmp):
                    raise RuntimeError(
                        f"参评方 {pid_s} 在 raw-exports-manifest.json 与 submissions-lock.json 之间 {k_cmp} 不一致！"
                    )

    return {
        "verified": True,
        "case_id": cfg["case_id"],
        "contestant_count": len(lock_by_id),
        "completed_count": completed_cnt,
        "tender_sha256": tender_sha,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="BidBench v2 参评原件交卷锁证与双向完整性核验器")
    ap.add_argument("--case-dir", type=Path, required=True, help="单场目录，如 cases/M001_...")
    ap.add_argument("--verify-only", action="store_true", help="只读核验已有 submissions-lock.json 完整性")
    ap.add_argument(
        "--pre-rubric-snapshot",
        action="store_true",
        help="v2.0 阶段 A：在 5 家导出 .docx 后、推送云端 lock-rubric.yml 前立即生成 raw-exports-manifest.json 原件快照",
    )
    ap.add_argument("--allow-pilot", action="store_true", help="允许演练校准场次跳过正式锁表硬门禁")
    ap.add_argument("--sync-case-config", action="store_true", help="生成锁文件时同步写回 case-config.json 中的 sha256")
    ap.add_argument("--recording", type=Path, action="append", default=[], help="可选：附加全程录屏文件路径以记录哈希")
    ap.add_argument("--out", type=Path, default=None, help="默认写入 <case-dir>/submissions-lock.json（快照模式默认写入 raw-exports-manifest.json）")
    args = ap.parse_args()

    if args.verify_only:
        res = verify_submissions_lock(args.case_dir, allow_pilot=args.allow_pilot)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    lock_doc = build_submissions_lock(
        args.case_dir,
        allow_pilot=args.allow_pilot,
        pre_rubric_snapshot=args.pre_rubric_snapshot,
        recording_paths=args.recording,
        sync_case_config=args.sync_case_config,
    )
    default_name = "raw-exports-manifest.json" if args.pre_rubric_snapshot else "submissions-lock.json"
    out_p = args.out or (args.case_dir.resolve() / default_name)
    out_p.write_text(json.dumps(lock_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[LOCKED] 已写入 {out_p} (共锁定 {len(lock_doc['entries'])} 家参评记录)")


if __name__ == "__main__":
    main()
