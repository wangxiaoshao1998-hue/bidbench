#!/usr/bin/env python3
"""BidBench 参评软件「零锚定探索选配 -> 独立盲审天花板 -> 后置历史差异核验」门禁工具。

核心规程（v2.0）：
1. 选配阶段（零历史锚定）：严禁在选配前向选配 Agent 投喂任何历史选项名称或 #000 种子基线；
   选配 Agent 须点开页面全部模型下拉框、版式卡与折叠高级设置，自主选定当日可见最高商用档并截取展开态与选中态全图，严禁点击开始生成。
2. 独立复查阶段（盲审页面天花板）：独立复查 Agent 不看文字汇报、不看历史配置，仅凭实时页面与展开态截图盲读当前高亮项、
   预估消耗并确认“画面无任何未点亮的更高商用档位或图文增强开关”。
3. 后置历史差异报警（#001 自然沉淀，#002 起自动对比）：等前两步独立选定后，再运行本工具与最近一次经核准的正式场次对比
   「选项组合 + 预估消耗量级（缩水 >=15% 告警）」；任何差异须明确判定为厂商升级（放行并更新后续基线）或漏点退化（打回重选，严禁发车）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from preflight_balance_gate import (  # noqa: E402
    collect_historical_max_single_bid_cost,
    evaluate_vendor_balance_redundancy,
)

LOW_TIER_SUSPECT_REGEX = re.compile(r"(基础|标准写作|标准版|默认|纯文字|纯文本|无配图|无表格|少量表格|快速模式|小篇幅)")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _extract_numbers(text: str) -> list[float]:
    return [float(x.replace(",", "")) for x in re.findall(r"\d+(?:,\d+)*(?:\.\d+)?", text or "")]


def _parse_numeric_delta(before: str, after: str) -> list[float]:
    nums_b = _extract_numbers(before)
    nums_a = _extract_numbers(after)
    deltas: list[float] = []
    for nb, na in zip(nums_b, nums_a):
        if nb > na and (nb - na) > 0:
            deltas.append(round(nb - na, 4))
    return deltas


def load_latest_approved_historical_reference(cases_root: Path, current_seq: int) -> dict[str, dict[str, Any]]:
    """按厂商回溯最近一场 `< current_seq` 且经复查签收无退化标记的已完成正式赛作为后置对比参照（防止错误基线遗传）。"""
    candidates: list[tuple[int, Path, dict[str, Any]]] = []
    if not cases_root.exists():
        return {}
    for d in cases_root.iterdir():
        cp = d / "case-config.json"
        lp = d / "submissions-lock.json"
        if d.is_dir() and cp.exists() and lp.exists():
            cfg = json.loads(cp.read_text(encoding="utf-8"))
            if cfg.get("season_track") == "pilot_calibration_v0":
                continue
            seq = int(cfg.get("match_seq") or 0)
            if 0 < seq < current_seq:
                candidates.append((seq, d, cfg))
    if not candidates:
        return {}

    candidates.sort(key=lambda x: x[0], reverse=True)
    history: dict[str, dict[str, Any]] = {}

    for ref_seq, ref_dir, ref_cfg in candidates:
        sub_lock = json.loads((ref_dir / "submissions-lock.json").read_text(encoding="utf-8"))
        lock_by_id = {str(e.get("id") or e.get("vendor_id") or ""): e for e in sub_lock.get("entries", [])}
        recheck_p = ref_dir / "evidence" / "preflight_recheck.json"
        recheck_by_id: dict[str, dict[str, Any]] = {}
        if recheck_p.is_file():
            rc_obj = json.loads(recheck_p.read_text(encoding="utf-8"))
            recheck_by_id = {str(v.get("vendor_id") or ""): v for v in rc_obj.get("vendors", [])}

        for c in ref_cfg.get("contestants", []):
            vid = str(c.get("id") or "")
            if not vid or vid in history:
                continue
            le = lock_by_id.get(vid, {})
            st = str(le.get("generation_status") or c.get("generation_status") or "completed")
            if st != "completed":
                continue
            rc_v = recheck_by_id.get(vid, {})
            if rc_v.get("exclude_from_future_baseline"):
                continue

            fname = str(le.get("submission_file") or c.get("submission_file") or "")
            doc_p = ref_dir / "submissions" / fname
            media_cnt: int | None = None
            if doc_p.exists():
                try:
                    with zipfile.ZipFile(doc_p) as zf:
                        media_cnt = sum(1 for n in zf.namelist() if n.startswith("word/media/") and not n.endswith("/"))
                except Exception:
                    media_cnt = None

            b_before = str(le.get("balance_before") or c.get("balance_before") or "")
            b_after = str(le.get("balance_after") or c.get("balance_after") or "")
            deltas = _parse_numeric_delta(b_before, b_after)
            history[vid] = {
                "ref_match_seq": ref_seq,
                "ref_case_id": ref_cfg.get("case_id"),
                "software_version": c.get("software_version"),
                "selected_bundle": c.get("selected_bundle") or {},
                "balance_before": b_before,
                "balance_after": b_after,
                "numeric_deductions": [f"{d:g}" for d in deltas],
                "primary_deduction_value": deltas[0] if deltas else None,
                "byte_size": le.get("byte_size"),
                "table_count": le.get("table_count"),
                "media_file_count": media_cnt,
            }
    return history


def build_preflight_alert_report(case_dir: Path, blind_readback: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg_p = case_dir / "case-config.json"
    if not cfg_p.exists():
        raise FileNotFoundError(f"未找到 {cfg_p}")
    cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
    cur_seq = int(cfg.get("match_seq") or 0)
    history = load_latest_approved_historical_reference(case_dir.parent, cur_seq)
    hist_max_costs = collect_historical_max_single_bid_cost(case_dir.parent)
    ev_dir = case_dir / "evidence"
    rb_vendors = (blind_readback or {}).get("vendors") or {}

    vendor_reports: list[dict[str, Any]] = []
    total_alerts = 0

    for c in cfg.get("contestants", []):
        vid = str(c.get("id") or "")
        dname = str(c.get("display_name") or vid)
        cur_bundle: dict[str, Any] = c.get("selected_bundle") or {}
        cur_ver = str(c.get("software_version") or "")
        est_cost_str = str(c.get("estimated_cost") or cur_bundle.get("estimated_cost") or "").strip()
        hist = history.get(vid)
        rb_info = rb_vendors.get(vid) if isinstance(rb_vendors, dict) else None

        shot_paths = sorted(ev_dir.glob(f"config_before_{vid}*.png")) if ev_dir.exists() else []
        shots = [str(p.relative_to(case_dir)) for p in shot_paths]
        shot_hashes = {str(p.relative_to(case_dir)): _sha256_file(p) for p in shot_paths}
        alerts: list[str] = []

        if not shots:
            alerts.append(f"缺少发车前配置现场截图（需保存展开态与选中态 evidence/config_before_{vid}*.png）")

        # 0. 硬门禁：测前实时余额满足「本场 1 本 + 至少冗余 1 本（>= 2.0 本）」安全水位
        bal_before_cur = str(c.get("balance_before") or "").strip()
        bal_chk = evaluate_vendor_balance_redundancy(vid, bal_before_cur, hist_max_costs=hist_max_costs)
        if not bal_chk["passed"]:
            for df in bal_chk["deficits"]:
                alerts.append(f"[余额冗余硬门禁未通过 · 须至少冗余1本标书] {df}")

        # 1. 疑似默认低档字眼警觉
        for k, val in cur_bundle.items():
            sval = str(val)
            m = LOW_TIER_SUSPECT_REGEX.search(sval)
            if m:
                alerts.append(f"当前 `{k}={sval}` 含疑似默认/低档词「{m.group(1)}」，请核查是否漏点更高档位")

        # 2. 独立复查 Agent 盲读页面天花板核验
        if rb_info:
            if rb_info.get("unselected_higher_tier_found"):
                alerts.append(
                    f"[天花板复查阻断] 独立复查在页面/下拉菜单中发现未点亮的更高档位或图文开关：{rb_info.get('unselected_detail') or '请立即回退重选'}"
                )

        # 3. 后置历史差异报警（#001 自然沉淀，#002 起逐字段 + 预估消耗量级双对比）
        has_diff = False
        if hist:
            h_ver = str(hist.get("software_version") or "")
            if h_ver and cur_ver and h_ver != cur_ver:
                has_diff = True
                alerts.append(f"软件版本号变化：#{hist['ref_match_seq']:03d} `{h_ver}` -> 本场 `{cur_ver}`（核实是否上线新旗舰模型/新开关）")

            h_bundle: dict[str, Any] = hist.get("selected_bundle") or {}
            for k in sorted(set(h_bundle.keys()) | set(cur_bundle.keys())):
                hv = str(h_bundle.get(k, "<未记录>"))
                cv = str(cur_bundle.get(k, "<未记录>"))
                if hv != cv:
                    has_diff = True
                    alerts.append(f"与 #{hist['ref_match_seq']:03d} 选型差异 `{k}`：历史 `{hv}` vs 本场 `{cv}`（须确认是新版升级还是漏点退化）")

            prev_val = hist.get("primary_deduction_value")
            est_nums = _extract_numbers(est_cost_str)
            if prev_val and prev_val > 0 and est_nums:
                if est_nums[0] < prev_val * 0.85:
                    has_diff = True
                    alerts.append(
                        f"[预估消耗缩水警觉] 本场预估消耗 ({est_cost_str}) 低于 #{hist['ref_match_seq']:03d} 实扣基线 ({prev_val:g}) 超过 15%，高度疑似漏选增强图文或高阶子开关！"
                    )

            if hist.get("media_file_count") is not None and int(hist["media_file_count"]) < 10:
                alerts.append(
                    f"历史警觉：#{hist['ref_match_seq']:03d} 仅产出 {hist['media_file_count']} 张配图，本场须重点核验图文增强档是否点亮"
                )
        else:
            alerts.append("首场无历史记录（禁止人工预喂 #000 基线），须由独立复查 Agent 点开全部下拉框与折叠设置确认已达页面天花板；本场完赛后自然沉淀为首份参照档案")

        total_alerts += len(alerts)
        vendor_reports.append({
            "vendor_id": vid,
            "display_name": dname,
            "current_version": cur_ver,
            "current_selected_bundle": cur_bundle,
            "estimated_cost": est_cost_str,
            "balance_redundancy_check": bal_chk,
            "config_screenshots": shots,
            "config_screenshot_sha256": shot_hashes,
            "blind_readback": rb_info,
            "historical_reference": hist,
            "has_historical_diff": has_diff,
            "alert_count": len(alerts),
            "alerts": alerts,
        })

    return {
        "schema": "bidbench.preflight_recheck.v2",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "case_id": cfg.get("case_id"),
        "match_seq": cur_seq,
        "total_alerts": total_alerts,
        "philosophy": "先零历史锚定探索选配，再独立盲审页面天花板，最后做后置历史差异核验；未签收本凭证前物理禁止点击开始生成。",
        "vendors": vendor_reports,
    }


def record_recheck_signoff(
    case_dir: Path,
    reviewer_note: str,
    verified_by: str,
    blind_readback_path: Path | None = None,
) -> Path:
    blind_rb = json.loads(blind_readback_path.read_text(encoding="utf-8")) if (blind_readback_path and blind_readback_path.is_file()) else None
    rep = build_preflight_alert_report(case_dir, blind_readback=blind_rb)

    missing_shots = [v["display_name"] for v in rep["vendors"] if not v["config_screenshots"]]
    if missing_shots:
        raise RuntimeError(f"无法签署发车前复查单：以下厂商缺少现场配置截图 config_before_<vendor>*.png：{missing_shots}")

    low_balance_vendors = [
        f"{v['display_name']} ({'；'.join(v['balance_redundancy_check']['deficits'])})"
        for v in rep["vendors"]
        if not v.get("balance_redundancy_check", {}).get("passed", False)
    ]
    if low_balance_vendors:
        raise RuntimeError(
            "无法签署发车前复查单：以下厂商测前余额未达到『本场 1 本 + 至少冗余 1 本（>=2 本标书）』硬门禁：\n  - "
            + "\n  - ".join(low_balance_vendors)
        )

    if blind_rb is not None:
        rb_map = (blind_rb.get("vendors") or {}) if isinstance(blind_rb, dict) else {}
        for v in rep["vendors"]:
            vid = v["vendor_id"]
            rv = rb_map.get(vid)
            if not isinstance(rv, dict):
                raise RuntimeError(f"独立盲读复查记录缺少厂商 {vid} ({v['display_name']})")
            if rv.get("unselected_higher_tier_found"):
                raise RuntimeError(f"[发车阻断] 独立复查发现 {v['display_name']} 存在未点亮的更高档位：{rv.get('unselected_detail')}")
            if not rv.get("dropdowns_and_advanced_expanded_checked", False):
                raise RuntimeError(f"[发车阻断] {v['display_name']} 未确认已展开全部模型下拉框与折叠高级设置核验")
            if v["has_historical_diff"] and rv.get("diff_resolution") not in {"vendor_upgrade_verified", "legitimate_match_constraint"}:
                raise RuntimeError(
                    f"[历史差异未消解阻断] {v['display_name']} 与上场存在选型或预估扣费差异，复查结论必须明确核实为 "
                    f"`vendor_upgrade_verified`（新版升级）或打回重选，当前为: {rv.get('diff_resolution')!r}"
                )

    rep["recheck_signed_off"] = True
    rep["verified_by"] = verified_by
    rep["reviewer_note"] = reviewer_note
    rep["signed_off_at_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")

    out_p = case_dir / "evidence" / "preflight_recheck.json"
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out_p


def main() -> None:
    ap = argparse.ArgumentParser(description="后置对比 5 家选型与历史核准记录差异，并签发发车前独立盲审凭证")
    ap.add_argument("--case-dir", type=Path, required=True, help="当前场次目录 cases/Mxxx_...")
    ap.add_argument("--blind-readback", type=Path, default=None, help="独立复查 Agent 盲读页面与展开态的 JSON 结果文件")
    ap.add_argument("--signoff-note", type=str, default="", help="独立视觉复查确认无误后的签收说明（传入则落盘 preflight_recheck.json）")
    ap.add_argument("--verified-by", type=str, default="independent_recheck_subagent", help="复查执行者标识")
    args = ap.parse_args()

    if args.signoff_note.strip():
        out_p = record_recheck_signoff(args.case_dir, args.signoff_note.strip(), args.verified_by.strip(), args.blind_readback)
        print(f"[RECHECK SIGNED OFF] 已写入发车前独立复查凭证: {out_p}")
    else:
        rb = json.loads(args.blind_readback.read_text(encoding="utf-8")) if (args.blind_readback and args.blind_readback.is_file()) else None
        rep = build_preflight_alert_report(args.case_dir, blind_readback=rb)
        print(json.dumps(rep, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
