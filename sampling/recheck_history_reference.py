#!/usr/bin/env python3
"""BidBench 参评软件选型「历史参考警觉 + 独立复查留痕」工具（零写死 UI 词条 / 零固定标准答案）.

核心设计哲学：
- 历史选择不是标准答案（网站随时可能改版、改词、上线更新一代模型），而是「参考警觉雷达（Alert Reference）」。
- 在 5 家选好条件、尚未点击扣费“开始生成”前运行本脚本：
  1. 自动从 cases/ 读取最近已完成正式场次的各家历史选型、历史实扣额度、历史成稿体积/图片数作为参考基线；
  2. 对比当前场次 case-config.json 中拟选配置与现场配置截图（evidence/config_before_<vendor>.png）；
  3. 凡与历史选型不同、或包含疑似默认低档字眼（基础/标准/默认/纯文字/无配图/快速模式等）、或缺少现场配置截图的，
     一律标为 `⚠️ 警觉项（ALERT）`——不强制退回旧配置，而是强制复查员（独立 research 子智能体）对照现场截图
     明确判定「确系网站改版/新模型升级」还是「漏点/点错需修正」，并将复查结论落盘至 evidence/preflight_recheck.json。
"""
from __future__ import annotations

import argparse
import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import sys

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from preflight_balance_gate import (  # noqa: E402
    collect_historical_max_single_bid_cost,
    evaluate_vendor_balance_redundancy,
)

LOW_TIER_SUSPECT_REGEX = re.compile(r"(基础|标准写作|标准版|默认|纯文字|纯文本|无配图|无表格|少量表格|快速模式|小篇幅)")


def _parse_numeric_delta(before: str, after: str) -> list[str]:
    """提取余额字符串中的数值差仅作量级参考（不作死阈值拦截）。"""
    nums_b = [float(x.replace(",", "")) for x in re.findall(r"\d+(?:,\d+)*(?:\.\d+)?", before or "")]
    nums_a = [float(x.replace(",", "")) for x in re.findall(r"\d+(?:,\d+)*(?:\.\d+)?", after or "")]
    deltas: list[str] = []
    for nb, na in zip(nums_b, nums_a):
        if nb > na and (nb - na) > 0:
            diff = nb - na
            deltas.append(f"{diff:g}")
    return deltas


def load_latest_historical_reference(cases_root: Path, current_seq: int) -> dict[str, dict[str, Any]]:
    """从最近一场 `< current_seq` 的已封存正式赛中动态提取每家的历史选型与实测产出参考。"""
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
    ref_seq, ref_dir, ref_cfg = candidates[0]
    sub_lock = json.loads((ref_dir / "submissions-lock.json").read_text(encoding="utf-8"))
    lock_by_id = {str(e.get("id")): e for e in sub_lock.get("entries", [])}

    history: dict[str, dict[str, Any]] = {}
    for c in ref_cfg.get("contestants", []):
        vid = str(c.get("id") or "")
        if not vid:
            continue
        le = lock_by_id.get(vid, {})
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
        history[vid] = {
            "ref_match_seq": ref_seq,
            "ref_case_id": ref_cfg.get("case_id"),
            "software_version": c.get("software_version"),
            "selected_bundle": c.get("selected_bundle") or {},
            "balance_before": b_before,
            "balance_after": b_after,
            "numeric_deductions": _parse_numeric_delta(b_before, b_after),
            "byte_size": le.get("byte_size"),
            "table_count": le.get("table_count"),
            "media_file_count": media_cnt,
        }
    return history


def build_preflight_alert_report(case_dir: Path) -> dict[str, Any]:
    cfg_p = case_dir / "case-config.json"
    if not cfg_p.exists():
        raise FileNotFoundError(f"未找到 {cfg_p}")
    cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
    cur_seq = int(cfg.get("match_seq") or 0)
    history = load_latest_historical_reference(case_dir.parent, cur_seq)
    hist_max_costs = collect_historical_max_single_bid_cost(case_dir.parent)
    ev_dir = case_dir / "evidence"

    vendor_reports: list[dict[str, Any]] = []
    total_alerts = 0

    for c in cfg.get("contestants", []):
        vid = str(c.get("id") or "")
        dname = str(c.get("display_name") or vid)
        cur_bundle: dict[str, Any] = c.get("selected_bundle") or {}
        cur_ver = str(c.get("software_version") or "")
        hist = history.get(vid)

        shots = sorted(str(p.relative_to(case_dir)) for p in ev_dir.glob(f"config_before_{vid}*.png")) if ev_dir.exists() else []
        alerts: list[str] = []

        if not shots:
            alerts.append(f"缺少发车前配置现场截图（需保存 evidence/config_before_{vid}.png 供视觉复查）")

        # 0. 硬门禁：校验测前实时余额满足「本场 1 本 + 至少冗余 1 本（>= 2.0 本）」安全水位
        bal_before_cur = str(c.get("balance_before") or "").strip()
        bal_chk = evaluate_vendor_balance_redundancy(
            vid,
            bal_before_cur,
            hist_max_costs=hist_max_costs,
        )
        if not bal_chk["passed"]:
            for df in bal_chk["deficits"]:
                alerts.append(f"[余额冗余硬门禁未通过 · 须至少冗余1本标书] {df}")

        # 1. 检查当前选型字面是否出现疑似默认低档词（仅作警觉提示，不武断判错）
        for k, val in cur_bundle.items():
            sval = str(val)
            m = LOW_TIER_SUSPECT_REGEX.search(sval)
            if m:
                alerts.append(f"当前 `{k}={sval}` 含疑似默认/低档词「{m.group(1)}」，请看截图复查是否漏选更高档位")

        # 2. 与最近一场历史选择逐字段比对（历史不是标准答案，任何差异或历史曾遗留的异常均触发警觉复核）
        if hist:
            h_ver = str(hist.get("software_version") or "")
            if h_ver and cur_ver and h_ver != cur_ver:
                alerts.append(f"软件版本号发生变化：上场 #{hist['ref_match_seq']:03d} 为 `{h_ver}` -> 本场 `{cur_ver}`（请留意界面是否新增更高旗舰功能）")

            h_bundle: dict[str, Any] = hist.get("selected_bundle") or {}
            all_keys = sorted(set(h_bundle.keys()) | set(cur_bundle.keys()))
            for k in all_keys:
                hv = str(h_bundle.get(k, "<未记录>"))
                cv = str(cur_bundle.get(k, "<未记录>"))
                if hv != cv:
                    alerts.append(
                        f"与上场 #{hist['ref_match_seq']:03d} 选型差异 `{k}`：历史 `{hv}` vs 本场 `{cv}`（请确认是新模型/改版升级，还是漏点）"
                    )
            if hist.get("media_file_count") is not None and int(hist["media_file_count"]) < 10:
                alerts.append(
                    f"历史警觉：上场 #{hist['ref_match_seq']:03d} 该厂商导出仅 {hist['media_file_count']} 张图（曾存在配图档位偏低），本场请重点复查图文开关！"
                )
        else:
            alerts.append("尚无历史正式场次可对照（首场基线），请逐项视觉复查当前页面所有可选最高档")

        total_alerts += len(alerts)
        vendor_reports.append({
            "vendor_id": vid,
            "display_name": dname,
            "current_version": cur_ver,
            "current_selected_bundle": cur_bundle,
            "balance_redundancy_check": bal_chk,
            "config_screenshots": shots,
            "historical_reference": hist,
            "alert_count": len(alerts),
            "alerts": alerts,
        })

    return {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "case_id": cfg.get("case_id"),
        "match_seq": cur_seq,
        "total_alerts": total_alerts,
        "philosophy": "历史选择仅作参考警觉，不作死答案；所有警觉项须结合当日配置截图由独立复查流程确认后方可发车。",
        "vendors": vendor_reports,
    }


def record_recheck_signoff(case_dir: Path, reviewer_note: str, verified_by: str) -> Path:
    rep = build_preflight_alert_report(case_dir)
    missing_shots = [v["display_name"] for v in rep["vendors"] if not v["config_screenshots"]]
    if missing_shots:
        raise RuntimeError(f"无法签署发车前复查单：以下厂商缺少现场配置截图 config_before_<vendor>.png：{missing_shots}")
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

    rep["recheck_signed_off"] = True
    rep["verified_by"] = verified_by
    rep["reviewer_note"] = reviewer_note
    rep["signed_off_at_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")

    out_p = case_dir / "evidence" / "preflight_recheck.json"
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out_p


def main() -> None:
    ap = argparse.ArgumentParser(description="生成 5 家选型与历史参考的对比警觉清单，并记录独立复查签收单")
    ap.add_argument("--case-dir", type=Path, required=True, help="当前场次目录 cases/Mxxx_...")
    ap.add_argument("--signoff-note", type=str, default="", help="独立视觉复查确认无误后的签收说明（传入则落盘 preflight_recheck.json）")
    ap.add_argument("--verified-by", type=str, default="independent_recheck_subagent", help="复查执行者标识")
    args = ap.parse_args()

    if args.signoff_note.strip():
        out_p = record_recheck_signoff(args.case_dir, args.signoff_note.strip(), args.verified_by.strip())
        print(f"[RECHECK SIGNED OFF] 已写入发车前独立复查凭证: {out_p}")
    else:
        rep = build_preflight_alert_report(args.case_dir)
        print(json.dumps(rep, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
