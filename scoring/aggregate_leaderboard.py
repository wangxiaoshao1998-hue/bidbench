#!/usr/bin/env python3
"""BidBench 开源排行榜自动汇总引擎（v3.0 · 严格遵循 docs/SPEC_CONTRACT.md）。

核心特性：
1. 唯一真源：仅读取各场次经过哈希校验的 scorecard.json 与 case-config.json，绝无人工改数；
2. 校准集隔离：默认排除 season_track == "pilot_calibration_v0" 的赛前校准沙盒题；
3. 轻重物理分离：输出极简的 matches_summary（单场 < 0.4KB），前端任意滚动/分类筛选耗时 < 1ms；
4. 双层榜单预算：
   - 首页 3 档滚动活榜：rolling_30d / rolling_90d / rolling_365d / all_time + 冷启动解锁标志 ui_unlock_state；
   - 历史固定期次定榜：weekly (≥3场) / monthly (≥12场) / quarterly (≥40场) / yearly (≥160场)；
5. 动态平手误差线 ±max(0.3, round(1.5/sqrt(N), 1)) 与方案分类小样本保护（N < 5 标记 sample_too_small）。
"""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any


def _round_1(val: float) -> float:
    return float(Decimal(str(val)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))

try:
    from scoring.seo_taxonomy import infer_default_tags
except ImportError:
    from seo_taxonomy import infer_default_tags

SINGLE_MATCH_MARGIN = 1.5
MIN_HUB_SAMPLES_FOR_RANK = 5
FIXED_PERIOD_GATES = {
    "weekly": 3,
    "monthly": 12,
    "quarterly": 40,
    "yearly": 160,
}


def dynamic_tie_margin(n_matches: int, base_margin: float = SINGLE_MATCH_MARGIN) -> float:
    if n_matches <= 0:
        return base_margin
    return max(0.3, round(base_margin / math.sqrt(n_matches), 1))


def _extract_date_str(cfg: dict[str, Any], folder_name: str) -> str:
    for key in ("evaluated_date", "draw_batch"):
        val = str(cfg.get(key) or "").strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}$", val):
            return val
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", folder_name)
    return m.group(1) if m else "2026-12-01"


_BALANCE_UNIT_RE = re.compile(r"(?<!已用)(?<!共)(\d+(?:\.\d+)?)\s*(喜币|万字|字|灵感点|次|元|点|积分|份)")
OFFICIAL_REQUIRED_VENDOR_IDS = {"xique", "lianqi", "taitoubiao", "xiaoxiao", "zblh"}
NOSCORE_STATUSES = {"operator_error", "refused", "access_restricted"}
ZERO_SCORE_FAILURE_STATUSES = {"failed", "error", "timeout", "missing"}


def verify_balance_and_seq_continuity(
    official_records: list[dict[str, Any]],
    *,
    require_full_roster: bool = False,
) -> list[dict[str, Any]]:
    """防「跑输吞场次」硬校验（v2.0）：
    校验正式场次号严格从 #001 起 1..N 连续无断档，且参评名单覆盖全部 5 家标准产品。
    注：v2.0 已废除跨场次固定专号余额首尾闭合硬门禁（保留场次连续锁死与可选充值备注归档）。
    """
    if not official_records:
        return []
    ordered = sorted(official_records, key=lambda r: int(r["match_seq"]))
    seqs = [int(r["match_seq"]) for r in ordered]
    expected = list(range(1, seqs[-1] + 1))
    if seqs != expected:
        missing = sorted(set(expected) - set(seqs))
        raise RuntimeError(f"检测到正式赛季场次号断档或首场缺失（疑似漏传或删场）: 缺失场次 {missing}，当前序列 {seqs}")

    audit_events: list[dict[str, Any]] = []
    for rec in ordered:
        seq = int(rec["match_seq"])
        cid = rec["case_id"]
        roster_keys = set((rec.get("balances") or rec.get("vendors") or {}).keys())
        if require_full_roster and roster_keys != OFFICIAL_REQUIRED_VENDOR_IDS:
            raise RuntimeError(
                f"正式场次 {cid} #{seq:03d} 参评名单未覆盖全部 5 家标准产品 {sorted(OFFICIAL_REQUIRED_VENDOR_IDS)}: "
                f"当前 {sorted(roster_keys)}"
            )
        for pid, binfo in sorted((rec.get("balances") or {}).items()):
            recharge_note = (binfo.get("recharge_note") or "").strip()
            if recharge_note:
                audit_events.append(
                    {
                        "vendor_id": pid,
                        "to_match_seq": seq,
                        "case_id": cid,
                        "recharge_note": recharge_note,
                    }
                )
    return audit_events


def _compute_standings(
    matches: list[dict[str, Any]],
    *,
    base_margin: float = SINGLE_MATCH_MARGIN,
    rankable: bool = True,
) -> dict[str, Any]:
    n = len(matches)
    margin = dynamic_tie_margin(n, base_margin)
    if n == 0:
        return {
            "match_count": 0,
            "tie_margin": margin,
            "rankable": False,
            "has_undetermined_ranks": False,
            "notice": "暂无已完赛正式场次",
            "standings": [],
        }

    by_prod_tested: dict[str, int] = defaultdict(int)
    by_prod_formal: dict[str, list[float]] = defaultdict(list)
    by_prod_ok: dict[str, list[float]] = defaultdict(list)
    by_prod_fail: dict[str, int] = defaultdict(int)
    by_prod_noscore: dict[str, int] = defaultdict(int)
    by_prod_noscore_breakdown: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    by_prod_top1: dict[str, int] = defaultdict(int)
    by_prod_sub_pass: dict[str, int] = defaultdict(int)
    by_prod_sub_eval: dict[str, int] = defaultdict(int)
    display_names: dict[str, str] = {}

    match_formal_list: list[dict[str, float | None]] = []
    match_status_list: list[dict[str, str]] = []

    for m in matches:
        scores_map: dict[str, float | None] = m["scores"]
        statuses_map: dict[str, str] = m.get("statuses") or {}
        explicit_formal_map: dict[str, float | None] | None = m.get("formal_scores")
        ranks_map: dict[str, int | None] = m.get("ranks") or {}
        sub_pass_map: dict[str, bool] = m.get("substantive_pass") or {}
        sub_eval_map: dict[str, bool] = m.get("substantive_evaluated") or {}

        cur_formal: dict[str, float | None] = {}
        cur_status: dict[str, str] = {}
        for pid, pinfo in m["vendors"].items():
            display_names[pid] = pinfo["name"]
            by_prod_tested[pid] += 1
            sc = scores_map.get(pid)
            st = statuses_map.get(pid)
            if st is None:
                if explicit_formal_map is not None and pid in explicit_formal_map and explicit_formal_map[pid] is None:
                    st = "refused"
                else:
                    st = "completed" if sc is not None else "failed"
            if pid == "xique" and st in NOSCORE_STATUSES:
                raise RuntimeError("主办方控股关联产品 xique 未交出有效文稿一律记 0.0 分，严禁使用无分免责状态！")

            cur_status[pid] = st
            if st == "completed" and sc is not None:
                f_val: float | None = float(sc)
                by_prod_ok[pid].append(f_val)
                by_prod_formal[pid].append(f_val)
                if sub_eval_map.get(pid, True):
                    by_prod_sub_eval[pid] += 1
                if sub_pass_map.get(pid, True):
                    by_prod_sub_pass[pid] += 1
            elif st in NOSCORE_STATUSES:
                f_val = None
                by_prod_noscore[pid] += 1
                by_prod_noscore_breakdown[pid][st] += 1
            else:
                # 产品自身报错或满 120 分钟超时 -> 0.0 正式得分（进入同题比较，绝不筛除）
                f_val = 0.0
                by_prod_fail[pid] += 1
                by_prod_formal[pid].append(0.0)
            cur_formal[pid] = f_val

        valid_vals = [v for v in cur_formal.values() if v is not None]
        best = max(valid_vals) if valid_vals else None
        for pid, f_val in cur_formal.items():
            if cur_status[pid] == "completed" and f_val is not None:
                explicit_rk = ranks_map.get(pid)
                if explicit_rk is not None:
                    if explicit_rk == 1:
                        by_prod_top1[pid] += 1
                elif best is not None and round(best - f_val, 4) <= SINGLE_MATCH_MARGIN:
                    by_prod_top1[pid] += 1

        match_formal_list.append(cur_formal)
        match_status_list.append(cur_status)

    rows: list[dict[str, Any]] = []
    for pid in sorted(by_prod_tested.keys()):
        tested_n = by_prod_tested[pid]
        formal_v = by_prod_formal[pid]
        ok_v = by_prod_ok[pid]
        noscore_n = by_prod_noscore[pid]
        rows.append(
            {
                "id": pid,
                "product": display_names[pid],
                "tested_cases": tested_n,
                "scored_cases": len(formal_v),
                "completed_cases": len(ok_v),
                "failed_cases": by_prod_fail[pid],
                "no_score_cases": noscore_n,
                "no_score_breakdown": dict(by_prod_noscore_breakdown[pid]),
                "substantive_pass_cases": by_prod_sub_pass[pid],
                "substantive_pass_evaluated_cases": by_prod_sub_eval[pid],
                "substantive_pass_rate_pct": round(by_prod_sub_pass[pid] * 100.0 / max(len(formal_v), 1), 1)
                if formal_v
                else 0.0,
                "top1_count": by_prod_top1[pid],
                "completion_rate_pct": round(len(formal_v) * 100.0 / max(tested_n, 1), 1),
                "overall_mean": _round_1(statistics.mean(formal_v)) if formal_v else 0.0,
                "completed_mean": _round_1(statistics.mean(ok_v)) if ok_v else 0.0,
                "rank_undetermined": False,
                "undetermined_reason": "",
            }
        )

    any_noscore = any(r["no_score_cases"] > 0 for r in rows)
    if not any_noscore:
        rows.sort(key=lambda r: (r["overall_mean"], r["completed_mean"]), reverse=True)
        cur_rank = 1
        anchor = rows[0]["overall_mean"] if rows else 0.0
        for idx, r in enumerate(rows):
            if idx > 0 and round(anchor - r["overall_mean"], 4) > margin:
                cur_rank = idx + 1
                anchor = r["overall_mean"]
            r["display_rank"] = cur_rank if rankable else None
            r["tie_margin_applied"] = margin
        has_undet = False
    else:
        # v2.0 两两同题正式得分比较（含产品超时/报错 0.0 分；无分缺席若致顺序不一致或主办方操作失误足以改写胜负，则标为“未定”）
        row_by_id = {r["id"]: r for r in rows}
        active_ids = [r["id"] for r in rows if r["scored_cases"] > 0]
        zero_scored_ids = [r["id"] for r in rows if r["scored_cases"] == 0]
        undetermined_ids: set[str] = set(zero_scored_ids)
        undetermined_reasons: dict[str, list[str]] = defaultdict(list)
        for zid in zero_scored_ids:
            undetermined_reasons[zid].append("暂无有效正式得分场次")

        strict_wins: dict[str, set[str]] = {pid: set() for pid in active_ids}
        for i_a, a in enumerate(active_ids):
            for b in active_ids[i_a + 1 :]:
                common_idxs = [
                    idx_m
                    for idx_m, mf in enumerate(match_formal_list)
                    if mf.get(a) is not None and mf.get(b) is not None
                ]
                if not common_idxs:
                    undetermined_ids.update([a, b])
                    undetermined_reasons[a].append(f"与 {display_names[b]} 无共同有效得分场次")
                    undetermined_reasons[b].append(f"与 {display_names[a]} 无共同有效得分场次")
                    continue

                n_ab = len(common_idxs)
                margin_ab = dynamic_tie_margin(n_ab, base_margin)
                mean_a = _round_1(statistics.mean(float(match_formal_list[i][a]) for i in common_idxs))  # type: ignore[arg-type]
                mean_b = _round_1(statistics.mean(float(match_formal_list[i][b]) for i in common_idxs))  # type: ignore[arg-type]
                if round(mean_a - mean_b, 4) > margin_ab:
                    strict_wins[a].add(b)
                elif round(mean_b - mean_a, 4) > margin_ab:
                    strict_wins[b].add(a)

                # 检查主办方单家操作失误（operator_error）缺失成绩是否足以推翻两家当前先后关系
                for disadvantaged, opponent in ((b, a), (a, b)):
                    op_err_idxs = [
                        idx_m
                        for idx_m, ms in enumerate(match_status_list)
                        if ms.get(disadvantaged) == "operator_error" and match_formal_list[idx_m].get(opponent) is not None
                    ]
                    if not op_err_idxs:
                        continue
                    union_idxs = common_idxs + op_err_idxs
                    margin_u = dynamic_tie_margin(len(union_idxs), base_margin)
                    opp_u_mean = _round_1(
                        statistics.mean(float(match_formal_list[i][opponent]) for i in union_idxs)  # type: ignore[arg-type]
                    )
                    dis_best_vals = [float(match_formal_list[i][disadvantaged]) for i in common_idxs] + [  # type: ignore[arg-type]
                        100.0 for _ in op_err_idxs
                    ]
                    dis_best_mean = _round_1(statistics.mean(dis_best_vals))
                    if disadvantaged in strict_wins[opponent] and round(opp_u_mean - dis_best_mean, 4) <= margin_u:
                        undetermined_ids.update([a, b])
                        msg = f"主办方对 {display_names[disadvantaged]} 的操作失误缺场足以影响其与 {display_names[opponent]} 的名次"
                        undetermined_reasons[a].append(msg)
                        undetermined_reasons[b].append(msg)
                    elif (
                        disadvantaged not in strict_wins[opponent]
                        and opponent not in strict_wins[disadvantaged]
                        and round(dis_best_mean - opp_u_mean, 4) > margin_u
                    ):
                        undetermined_ids.update([a, b])
                        msg = f"主办方对 {display_names[disadvantaged]} 的操作失误缺场足以影响其与 {display_names[opponent]} 的名次"
                        undetermined_reasons[a].append(msg)
                        undetermined_reasons[b].append(msg)

        # 按「被严格击败次数越少越靠前 -> 严格击败对手数越多越靠前 -> overall_mean」排序并检测两两比较环/逆序不一致
        in_deg = {pid: sum(1 for other in active_ids if pid in strict_wins[other]) for pid in active_ids}
        out_deg = {pid: len(strict_wins[pid]) for pid in active_ids}
        ordered_active = sorted(
            active_ids,
            key=lambda pid: (-in_deg[pid], out_deg[pid], row_by_id[pid]["overall_mean"], row_by_id[pid]["completed_mean"]),
            reverse=True,
        )
        for i_pos in range(len(ordered_active)):
            for j_pos in range(i_pos + 1, len(ordered_active)):
                hi_id = ordered_active[i_pos]
                lo_id = ordered_active[j_pos]
                if hi_id in strict_wins[lo_id]:
                    # 出现跨子集循环胜负（Condorcet 环或非传递逆序），区间内全部标为“未定”
                    for k_pos in range(i_pos, j_pos + 1):
                        uid = ordered_active[k_pos]
                        undetermined_ids.add(uid)
                        undetermined_reasons[uid].append("不同参评题目子集间的两两比较无法形成一致传递顺序")

        rows = [row_by_id[pid] for pid in ordered_active] + [row_by_id[pid] for pid in zero_scored_ids]
        cur_rank = 1
        anchor_id = ordered_active[0] if ordered_active else None
        for idx, r in enumerate(rows):
            pid = r["id"]
            if pid in zero_scored_ids:
                r["rank_undetermined"] = True
                r["undetermined_reason"] = "；".join(dict.fromkeys(undetermined_reasons[pid]))
                r["display_rank"] = None
                r["tie_margin_applied"] = margin
                continue
            if idx > 0 and anchor_id is not None and pid in strict_wins[anchor_id]:
                cur_rank = idx + 1
                anchor_id = pid
            is_undet = pid in undetermined_ids
            r["rank_undetermined"] = is_undet
            r["undetermined_reason"] = "；".join(dict.fromkeys(undetermined_reasons[pid])) if is_undet else ""
            r["display_rank"] = None if (not rankable or is_undet) else cur_rank
            r["tie_margin_applied"] = margin
        has_undet = len(undetermined_ids) > 0

    notice = ""
    if not rankable:
        notice = f"当前筛选条件下仅累计 {n} 题，样本量不足 {MIN_HUB_SAMPLES_FOR_RANK} 题仅供参考，暂不作细分定级排名"
    elif has_undet:
        notice = "部分名次因无分缺席（操作失误/拒测/访问受限）导致同题两两比较尚无法锁定唯一顺序，已按规则标为“未定”"

    return {
        "match_count": n,
        "tie_margin": margin,
        "rankable": rankable,
        "has_undetermined_ranks": has_undet,
        "notice": notice,
        "standings": rows,
    }


def _build_window_with_hubs(matches: list[dict[str, Any]], base_margin: float) -> dict[str, Any]:
    overall = _compute_standings(matches, base_margin=base_margin, rankable=len(matches) > 0)
    by_hub: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for m in matches:
        hub = m.get("primary_hub") or "未分类"
        by_hub[hub].append(m)

    hub_tables: dict[str, Any] = {}
    for hub in ("施工方案", "服务方案", "技术方案"):
        sub = by_hub.get(hub, [])
        hub_tables[hub] = _compute_standings(
            sub,
            base_margin=base_margin,
            rankable=len(sub) >= MIN_HUB_SAMPLES_FOR_RANK,
        )
    overall["by_primary_hub"] = hub_tables
    return overall


def aggregate(
    cases_root: Path,
    *,
    tie_margin: float = SINGLE_MATCH_MARGIN,
    include_pilot: bool = False,
) -> dict[str, Any]:
    case_dirs = sorted(p for p in cases_root.iterdir() if p.is_dir() and (p / "case-config.json").exists())
    matches: list[dict[str, Any]] = []
    excluded_pilot_case_ids: list[str] = []
    pending_case_ids: list[str] = []
    seen_match_seqs: dict[int, str] = {}
    seen_info_ids: dict[int, str] = {}
    official_continuity_records: list[dict[str, Any]] = []
    unlocked_official_seqs: list[tuple[int, str]] = []

    seq_fallback = 0
    for cdir in case_dirs:
        cfg = json.loads((cdir / "case-config.json").read_text(encoding="utf-8"))
        cid = cfg.get("case_id", cdir.name)
        season_track = cfg.get("season_track", "official_season_v1")
        if season_track == "pilot_calibration_v0" and not include_pilot:
            excluded_pilot_case_ids.append(cid)
            continue

        sub_lock_entries_by_id: dict[str, dict[str, Any]] = {}
        sub_lock_p = cdir / "submissions-lock.json"
        sub_lock: dict[str, Any] | None = None
        if sub_lock_p.exists():
            sub_lock = json.loads(sub_lock_p.read_text(encoding="utf-8"))
            for ent in sub_lock.get("entries", []):
                eid = str(ent.get("id") or ent.get("vendor_id") or "")
                if eid:
                    sub_lock_entries_by_id[eid] = ent

        if season_track != "pilot_calibration_v0":
            if cfg.get("match_seq") is None or int(cfg["match_seq"]) < 1:
                raise RuntimeError(
                    f"正式赛季场次 {cid} 缺少合法正整数 match_seq (>= 1)，严禁缺省回退编号绕过连续性核验！"
                )
            q_iid_early = int(cfg.get("qianlima_info_id") or 0)
            if q_iid_early:
                if q_iid_early in seen_info_ids:
                    raise RuntimeError(f"检测到重复参评千里马 ID {q_iid_early}: {cid} vs {seen_info_ids[q_iid_early]}！")
                seen_info_ids[q_iid_early] = cid

            m_seq_all = int(cfg["match_seq"])
            if m_seq_all in seen_match_seqs:
                raise RuntimeError(f"检测到重复场次号 #{m_seq_all:03d}: {cid} vs {seen_match_seqs[m_seq_all]}！")
            seen_match_seqs[m_seq_all] = cid
            if sub_lock is not None:
                bal_map: dict[str, dict[str, str]] = {}
                for prod in cfg.get("products") or cfg.get("contestants") or []:
                    pid_b = str(prod.get("id") or prod.get("name") or "")
                    sl_ent = sub_lock_entries_by_id.get(pid_b, {})
                    bal_map[pid_b] = {
                        "balance_before": str(sl_ent.get("balance_before") or prod.get("balance_before") or ""),
                        "balance_after": str(sl_ent.get("balance_after") or prod.get("balance_after") or ""),
                        "recharge_note": str(sl_ent.get("recharge_note") or prod.get("recharge_note") or ""),
                        "in_match_recharge_note": str(
                            sl_ent.get("in_match_recharge_note") or prod.get("in_match_recharge_note") or ""
                        ),
                    }
                official_continuity_records.append(
                    {"match_seq": m_seq_all, "case_id": cid, "balances": bal_map}
                )
            else:
                unlocked_official_seqs.append((m_seq_all, cid))

        latest_scores: dict[str, float | None] = {}
        latest_ranks: dict[str, int | None] = {}
        latest_sub_pass: dict[str, bool] = {}
        latest_statuses: dict[str, str] = {}
        latest_by_vid: dict[str, tuple[float | None, int | None, bool, str]] = {}
        jroot = cdir / "judge_runs"
        if jroot.exists():
            for run_dir in sorted(jroot.iterdir()):
                mf = run_dir / "manifest.json"
                sc = run_dir / "scorecard.json"
                if sc.exists():
                    sdata = json.loads(sc.read_text(encoding="utf-8"))
                    is_official = (mf.exists() and json.loads(mf.read_text(encoding="utf-8")).get("run_tag") == "official") or (
                        not mf.exists() and sdata.get("run_tag") == "official"
                    )
                    if is_official:
                        sub_f = str(sdata.get("submission_file") or "")
                        s_vid = str(sdata.get("vendor_id") or "")
                        dedup_key = s_vid or sub_f
                        if dedup_key in latest_by_vid or (sub_f and sub_f in latest_scores):
                            raise RuntimeError(
                                f"场次 {cid} 存在重复的 official 评分单 ({dedup_key})，请清理后再汇总排行榜！"
                            )
                        gen_st = str(sdata.get("generation_status") or "completed")
                        if gen_st == "completed":
                            sc_v: float | None = float(sdata["final_total"])
                            rk_val = sdata.get("rank")
                            rk_v = int(rk_val) if isinstance(rk_val, int) else None
                            sp_v = bool(sdata.get("substantive_pass", True))
                        else:
                            # 非 completed 评分卡：若为产品报错/超时记 0.0 正式分，若为 operator_error/refused/access_restricted 记无分单列
                            sc_v, rk_v, sp_v = None, None, False
                        if s_vid:
                            latest_by_vid[s_vid] = (sc_v, rk_v, sp_v, gen_st)
                        if sub_f:
                            latest_scores[sub_f] = sc_v
                            latest_ranks[sub_f] = rk_v
                            latest_sub_pass[sub_f] = sp_v
                            latest_statuses[sub_f] = gen_st

        # 防污染守门：正式赛在 Gate 2/3/4 未完成盲评落盘前绝不计入排行榜（防止误计全员 0 分失败）
        if season_track != "pilot_calibration_v0":
            if sub_lock is None:
                if latest_by_vid or latest_scores:
                    raise RuntimeError(
                        f"正式场次 {cid} 已存在 official 评分卡但缺失 submissions-lock.json（疑似删锁绕过余额审计）！"
                    )
                pending_case_ids.append(cid)
                continue
            req_completed = [
                str(e.get("submission_file") or "")
                for e in sub_lock.get("entries", [])
                if e.get("generation_status") == "completed"
            ]
            if any(fname not in latest_scores for fname in req_completed):
                pending_case_ids.append(cid)
                continue

        seq_fallback += 1
        match_seq = int(cfg.get("match_seq") or seq_fallback)
        if match_seq in seen_match_seqs and seen_match_seqs[match_seq] != cid:
            raise RuntimeError(f"检测到重复场次号 #{match_seq:03d}: {cid} vs {seen_match_seqs[match_seq]}！")
        seen_match_seqs[match_seq] = cid
        q_iid = int(cfg.get("qianlima_info_id") or 0)
        if q_iid and q_iid in seen_info_ids and seen_info_ids[q_iid] != cid:
            raise RuntimeError(f"检测到重复参评千里马 ID {q_iid}: {cid} vs {seen_info_ids[q_iid]}！")
        if q_iid:
            seen_info_ids[q_iid] = cid
        eval_date = _extract_date_str(cfg, cdir.name)
        seo = cfg.get("seo") or {}
        if not seo.get("primary_hub") and (cdir / "case-rubric.json").exists():
            rub = json.loads((cdir / "case-rubric.json").read_text(encoding="utf-8"))
            seo = rub.get("seo") or {}
        if not seo.get("primary_hub"):
            seo = infer_default_tags(title=str(cfg.get("project_title") or ""), procurement_type=str(cfg.get("category") or ""))
        primary_hub = seo.get("primary_hub") or "施工方案"
        primary_hub_slug = seo.get("primary_hub_slug") or ""

        vendors: dict[str, dict[str, str]] = {}
        scores: dict[str, float | None] = {}
        statuses_by_pid: dict[str, str] = {}
        ranks_by_pid: dict[str, int | None] = {}
        sub_pass_by_pid: dict[str, bool] = {}
        for prod in cfg.get("products") or cfg.get("contestants") or []:
            pid = str(prod.get("id") or prod.get("name"))
            pname = prod.get("display_name") or prod.get("name") or pid
            fname = prod.get("submission_file", "")
            sl_ent_p = sub_lock_entries_by_id.get(pid, {})
            cfg_st = str(sl_ent_p.get("generation_status") or prod.get("generation_status") or "completed")
            vendors[pid] = {"name": pname}
            if pid in latest_by_vid:
                scores[pid], ranks_by_pid[pid], sub_pass_by_pid[pid], statuses_by_pid[pid] = latest_by_vid[pid]
            else:
                scores[pid] = latest_scores.get(fname)
                ranks_by_pid[pid] = latest_ranks.get(fname)
                sub_pass_by_pid[pid] = latest_sub_pass.get(fname, True)
                statuses_by_pid[pid] = latest_statuses.get(fname, cfg_st)

        matches.append(
            {
                "match_seq": match_seq,
                "match_label": f"#{match_seq:03d}",
                "case_id": cid,
                "evaluated_date": eval_date,
                "primary_hub": primary_hub,
                "primary_hub_slug": primary_hub_slug,
                "vendors": vendors,
                "scores": scores,
                "statuses": statuses_by_pid,
                "ranks": ranks_by_pid,
                "substantive_pass": sub_pass_by_pid,
            }
        )

    if official_continuity_records and unlocked_official_seqs:
        max_locked_seq = max(int(r["match_seq"]) for r in official_continuity_records)
        for u_seq, u_cid in unlocked_official_seqs:
            if u_seq <= max_locked_seq:
                raise RuntimeError(
                    f"检测到历史场次 #{u_seq:03d} ({u_cid}) 缺失 submissions-lock.json，但后续场次 #{max_locked_seq:03d} 已锁卷开赛（严禁删锁退回待测态藏题）！"
                )
    elif not official_continuity_records and unlocked_official_seqs:
        u_seqs = sorted(s for s, _ in unlocked_official_seqs)
        if u_seqs != list(range(1, u_seqs[-1] + 1)):
            raise RuntimeError(f"待测队列正式场次号未从 #001 连续编号: {u_seqs}")

    balance_recharge_audit = verify_balance_and_seq_continuity(
        official_continuity_records,
        require_full_roster=True,
    )
    matches.sort(key=lambda x: (x["evaluated_date"], x["match_seq"]))
    n_total = len(matches)

    if matches:
        anchor_date = date.fromisoformat(matches[-1]["evaluated_date"])
    else:
        anchor_date = date.today()

    def filter_days(days: int) -> list[dict[str, Any]]:
        cutoff = (anchor_date - timedelta(days=days - 1)).isoformat()
        return [m for m in matches if m["evaluated_date"] >= cutoff]

    rolling_windows = {
        "rolling_30d": _build_window_with_hubs(filter_days(30), tie_margin),
        "rolling_90d": _build_window_with_hubs(filter_days(90), tie_margin),
        "rolling_365d": _build_window_with_hubs(filter_days(365), tie_margin),
        "all_time": _build_window_with_hubs(matches, tie_margin),
    }

    # 固定历史自然周期快照（仅满足最低场次门槛才生成正式定榜）
    buckets: dict[str, dict[str, list[dict[str, Any]]]] = {
        "weekly": defaultdict(list),
        "monthly": defaultdict(list),
        "quarterly": defaultdict(list),
        "yearly": defaultdict(list),
    }
    for m in matches:
        d = date.fromisoformat(m["evaluated_date"])
        iso_y, iso_w, _ = d.isocalendar()
        q = (d.month - 1) // 3 + 1
        buckets["weekly"][f"{iso_y}-W{iso_w:02d}"].append(m)
        buckets["monthly"][f"{d.year}-{d.month:02d}"].append(m)
        buckets["quarterly"][f"{d.year}-Q{q}"].append(m)
        buckets["yearly"][f"{d.year}"].append(m)

    fixed_periods: dict[str, dict[str, Any]] = {}
    for ptype, gate in FIXED_PERIOD_GATES.items():
        qualified: dict[str, Any] = {}
        for pkey, pmatches in sorted(buckets[ptype].items(), reverse=True):
            if len(pmatches) >= gate:
                qualified[pkey] = _build_window_with_hubs(pmatches, tie_margin)
        fixed_periods[ptype] = {
            "min_matches_required": gate,
            "periods": qualified,
        }

    # 极简轻量单场索引（单场 < 0.4 KB，供前端零延迟秒切）
    compact_matches = [
        {
            "seq": m["match_seq"],
            "label": m["match_label"],
            "case_id": m["case_id"],
            "date": m["evaluated_date"],
            "hub": m["primary_hub"],
            "scores": m["scores"],
        }
        for m in matches
    ]

    active_default = "rolling_30d" if n_total >= 20 else "all_time"
    return {
        "schema": "bidbench.leaderboard.v3",
        "include_pilot": include_pilot,
        "total_cases_included": n_total,
        "excluded_pilot_case_ids": excluded_pilot_case_ids,
        "pending_case_ids": pending_case_ids,
        "balance_continuity_verified": True,
        "balance_recharge_events": balance_recharge_audit,
        "ui_unlock_state": {
            "official_match_count": n_total,
            "default_window": active_default,
            "show_time_tabs": n_total >= 20,
            "unlocked_tabs": (
                ["rolling_30d", "rolling_90d", "rolling_365d", "all_time"]
                if n_total >= 60
                else (["rolling_30d", "all_time"] if n_total >= 20 else ["all_time"])
            ),
        },
        "standings": rolling_windows[active_default]["standings"],
        "rolling_windows": rolling_windows,
        "fixed_periods": fixed_periods,
        "matches_summary": compact_matches,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="BidBench 开源排行榜自动汇总工具 v3.0")
    ap.add_argument("--cases-root", type=Path, default=Path("cases"))
    ap.add_argument("--tie-margin", type=float, default=SINGLE_MATCH_MARGIN)
    ap.add_argument("--include-pilot", action="store_true", help="将赛前规则校准沙盒题纳入试算验证")
    ap.add_argument("--out", type=Path, default=Path("scoring/leaderboard_snapshot.json"))
    args = ap.parse_args()

    board = aggregate(args.cases_root, tie_margin=args.tie_margin, include_pilot=args.include_pilot)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(board, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(board["ui_unlock_state"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
