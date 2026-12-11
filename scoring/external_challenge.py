#!/usr/bin/env python3
"""BidBench v2.0 《外部未公开新题挑战榜》刚性核验、基线快照锁定与三级违规处置引擎（external_challenge.py）。

严格落实 v2.0 冻结规范（B-5 / A-1 / 页面 D）：
1. 4 条纯客观机器可查受理清单（validate_challenge_submission）：
   - 招标文件发布日期 >= 2026-12-11，且不在任何已公开候选池内，满足 6 条客观门槛（可评纯技术满分 >= 30 分）；
   - 使用公布的各家正式商用最高档位与统一 250 页档位配置；
   - 取首次生成任务，连续操作录屏、平台任务号与原始导出 .docx 指纹齐全且未篡改；
   - 同场包含喜鹊标书AI（xique）+ 至少 1 家与提交方无关联的第三方参评产品；
   - 被驳回的挑战连同逐条驳回理由公开保留在台账 / Issue 中。
2. 防灌水、同口径配对与正式基线快照锁定（evaluate_external_challenges）：
   - 所有合规挑战均公开报告与原稿；
   - 计入预警统计仅限：实名且与千里马/喜鹊无关联的独立提交方、单提交方每自然月最多计入前 2 场、
     剔除提交方自身关联产品作为对照基线、仅统计不含同场相对排位条款（requires_peer_comparison=False）的独立盲评场次；
   - 按「同一第三方对照产品 B + 同一标书大类 H」格子配对：当正式榜该格累计满 >= 3 场独立盲评场次时，
     每场挑战在入账时刻永久锁定截至当时的正式对照场号集合（locked_formal_match_ids）与平均分差快照（locked_formal_mean_gap）；
     后续主办方新跑的日常自测场绝不改写已入账挑战的锁定基线，无法冲销已触发的警示！
   - 单场挑战配对回落值 d(c, B) = Δ_formal_locked(c, B, H) - (S_xique(c) - S_B(c))，先对场内合格对照取均值，再跨格合并求总均值 d_bar；
     当计入预警池的有效挑战累计 >= 5 场且 d_bar > 4.0 分时，在首页喜鹊行亮起常驻橙色警示（仅代表外部自选样本分差回落提示，
     不自动停榜；仅当后续新增合规外部挑战样本将跨格平均回落拉回 <= 4.0 分内方可解除）。
3. 违规三级对称处置（apply_violation_ruling）：
   - challenge_tampered：挑战材料造假 -> 仅作废该条挑战并公开理由、重算外部统计，绝不误伤正式榜；
   - formal_submission_replaced：单场正式送评稿被替换 -> 作废受影响的该场正式成绩、保留原记录并重算名次；
   - systemic_cross_match_violation：证实存在跨场系统性违规且无法划清可信范围 -> 暂停涉事产品在受影响期间的总榜排名（5 家同尺适用）。
"""

from __future__ import annotations

import copy
import re
import statistics
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

CHALLENGE_MIN_PUBLISHED_DATE = "2026-12-11"
MIN_TECH_MAX_GATE = 30.0
MAX_COUNTED_PER_SUBMITTER_PER_MONTH = 2
MIN_FORMAL_BASELINE_PER_CELL = 3
WARNING_MIN_COUNTED_CHALLENGES = 5
WARNING_DROP_THRESHOLD = 4.0

AFFILIATED_VENDOR_ID = "xique"
THIRD_PARTY_VENDOR_IDS = {"lianqi", "taitoubiao", "xiaoxiao", "zblh"}
ALL_OFFICIAL_VENDOR_IDS = {AFFILIATED_VENDOR_ID} | THIRD_PARTY_VENDOR_IDS
VALID_PRIMARY_HUBS = {"施工方案", "服务方案", "技术方案"}
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")


def _round_1(val: float) -> float:
    return float(Decimal(str(val)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def _extract_month_key(ts_or_date: str | None) -> str:
    s = (ts_or_date or "").strip()
    if len(s) >= 7 and re.match(r"^\d{4}-\d{2}", s):
        return s[:7]
    return "unknown"


def validate_challenge_submission(
    challenge: dict[str, Any],
    published_pool_ids: set[str] | None = None,
) -> tuple[bool, list[str]]:
    """按 4 条纯客观机器可核验清单判定外部挑战是否合规受理（零主观裁量口）。"""
    reasons: list[str] = []
    pool_ids = {str(x).strip() for x in (published_pool_ids or set()) if str(x).strip()}

    # 清单 1：发布时间 >= 2026-12-11、不在任何已公开候选池、满足 6 条客观选件门槛
    pub_date = str(challenge.get("published_date") or "").strip()[:10]
    if not ISO_DATE_RE.match(pub_date) or pub_date < CHALLENGE_MIN_PUBLISHED_DATE:
        reasons.append(
            f"不符合受理条件 1：招标公告发布日期 ({pub_date or '空'}) 早于规则冻结日 {CHALLENGE_MIN_PUBLISHED_DATE} 或格式非法"
        )
    tender_id = str(challenge.get("qianlima_info_id") or challenge.get("tender_id") or "").strip()
    if bool(challenge.get("in_published_candidate_pool")) or (tender_id and tender_id in pool_ids):
        reasons.append(f"不符合受理条件 1：题目 ({tender_id or '未知'}) 已存在于公开候选池名单中，非未公开新题")
    tech_max = float(challenge.get("scorable_technical_max_score") or 0.0)
    if not bool(challenge.get("passes_six_objective_gates", True)) or tech_max < MIN_TECH_MAX_GATE:
        reasons.append(
            f"不符合受理条件 1：未通过 6 条客观选件门槛或可评纯技术满分 ({tech_max}) 低于 {MIN_TECH_MAX_GATE} 分"
        )

    # 清单 2：采用公布的正式商用最高档位与统一 250 页档位配置
    if not bool(challenge.get("official_top_tier_250p_config", False)):
        reasons.append("不符合受理条件 2：未采用公布的各家正式商用最高档位及统一 250 页档位配置")

    # 清单 3：首次生成任务、连续录屏与任务号齐全、原始导出 .docx 指纹完整未篡改
    if not bool(challenge.get("first_generation_task_verified", False)):
        reasons.append("不符合受理条件 3：未能证实送评稿来自该账号对该题发起的首次生成任务")
    if not bool(challenge.get("recording_and_task_id_complete", False)):
        reasons.append("不符合受理条件 3：缺少连续操作录屏或可核对的平台任务号/扣费凭证")
    if not bool(challenge.get("docx_untampered_verified", False)):
        reasons.append("不符合受理条件 3：原始导出 .docx 文件指纹缺失或校验未通过")

    # 清单 4：同场含喜鹊 + 至少 1 家与提交方无关联的第三方参评产品
    scores = challenge.get("scores") or {}
    if scores.get(AFFILIATED_VENDOR_ID) is None:
        reasons.append("不符合受理条件 4：同场未包含喜鹊标书AI (xique) 有效得分")

    sub_aff = {str(v).strip() for v in (challenge.get("submitter_affiliated_vendors") or []) if str(v).strip()}
    valid_third_party_opps = [
        vid
        for vid in sorted(THIRD_PARTY_VENDOR_IDS)
        if scores.get(vid) is not None and vid not in sub_aff
    ]
    if not valid_third_party_opps:
        reasons.append("不符合受理条件 4：同场缺少至少 1 家与提交方无利益关联的第三方参评产品有效成绩")

    hub = str(challenge.get("primary_hub") or "").strip()
    if hub not in VALID_PRIMARY_HUBS:
        reasons.append(f"标书大类 ({hub or '空'}) 不在标准三类 {sorted(VALID_PRIMARY_HUBS)} 内")

    return (len(reasons) == 0), reasons


def _snapshot_formal_cell_baseline(
    formal_matches: list[dict[str, Any]],
    *,
    opponent_id: str,
    primary_hub: str,
    cutoff_date: str | None = None,
) -> dict[str, Any]:
    """计算截至挑战入账时刻（cutoff_date）某一 (第三方对手 B, 标书大类 H) 格子的正式榜独立盲评基线快照。"""
    eligible: list[tuple[int, str, float]] = []
    for idx, fm in enumerate(formal_matches, start=1):
        if fm.get("voided") or fm.get("status") == "voided_submission_replaced":
            continue
        if str(fm.get("primary_hub") or "") != primary_hub:
            continue
        if bool(fm.get("has_peer_comparison_clauses", False)):
            continue
        ev_d = str(fm.get("evaluated_date") or "").strip()[:10]
        if cutoff_date and ISO_DATE_RE.match(cutoff_date) and ISO_DATE_RE.match(ev_d) and ev_d > cutoff_date:
            continue
        f_scores = fm.get("formal_scores") if "formal_scores" in fm else (fm.get("scores") or {})
        sx = f_scores.get(AFFILIATED_VENDOR_ID)
        sb = f_scores.get(opponent_id)
        if sx is None or sb is None:
            continue
        cid = str(fm.get("case_id") or f"M{int(fm.get('match_seq') or idx):03d}")
        m_seq = int(fm.get("match_seq") or idx)
        eligible.append((m_seq, cid, float(sx) - float(sb)))

    eligible.sort(key=lambda t: (t[0], t[1]))
    match_ids = [t[1] for t in eligible]
    gaps = [t[2] for t in eligible]
    ready = len(eligible) >= MIN_FORMAL_BASELINE_PER_CELL
    return {
        "opponent_id": opponent_id,
        "primary_hub": primary_hub,
        "baseline_ready": ready,
        "formal_sample_count": len(eligible),
        "locked_formal_match_ids": match_ids if ready else [],
        "locked_formal_mean_gap": round(statistics.mean(gaps), 4) if ready else None,
    }


def evaluate_external_challenges(
    challenges: list[dict[str, Any]],
    formal_matches: list[dict[str, Any]],
    *,
    published_pool_ids: set[str] | None = None,
) -> dict[str, Any]:
    """评估全部外部挑战记录，执行正式基线快照永久锁定，输出台账明细与首页预警状态。"""
    ordered_input = sorted(
        (copy.deepcopy(c) for c in challenges),
        key=lambda x: (str(x.get("submitted_at_utc") or x.get("evaluated_date") or ""), str(x.get("challenge_id") or "")),
    )

    submitter_month_counts: dict[tuple[str, str], int] = defaultdict(int)
    evaluated_rows: list[dict[str, Any]] = []
    counted_drops: list[float] = []
    accepted_total = 0
    voided_total = 0
    rejected_total = 0
    by_submitter_summary: dict[str, dict[str, Any]] = {}

    for ch in ordered_input:
        cid = str(ch.get("challenge_id") or "").strip() or f"EXT-{len(evaluated_rows) + 1:03d}"
        ch["challenge_id"] = cid
        sub_id = str(ch.get("submitter_id") or "anonymous").strip() or "anonymous"
        sub_name = str(ch.get("submitter_display_name") or sub_id).strip()
        is_realname = bool(ch.get("submitter_verified_realname", False))
        is_org_aff = bool(ch.get("submitter_affiliated_with_organizer", False))

        # 三级处置第 1 级：挑战材料造假 -> 仅作废该条挑战，不动正式榜
        if bool(ch.get("tamper_detected", False)) or ch.get("status") == "voided_tampered":
            voided_total += 1
            ch["status"] = "voided_tampered"
            ch["counted_in_warning"] = False
            ch["not_counted_reason"] = str(ch.get("void_reason") or "核实外部挑战提交材料存在篡改，该条挑战作废")
            evaluated_rows.append(ch)
            continue

        ok, rej_reasons = validate_challenge_submission(ch, published_pool_ids=published_pool_ids)
        if not ok:
            rejected_total += 1
            ch["status"] = "rejected"
            ch["rejection_reasons"] = rej_reasons
            ch["counted_in_warning"] = False
            ch["not_counted_reason"] = "；".join(rej_reasons)
            evaluated_rows.append(ch)
            continue

        accepted_total += 1
        scores = ch.get("scores") or {}
        sx = float(scores[AFFILIATED_VENDOR_ID])
        sub_aff = {str(v).strip() for v in (ch.get("submitter_affiliated_vendors") or []) if str(v).strip()}
        hub = str(ch["primary_hub"]).strip()
        cutoff_d = str(ch.get("locked_at_date") or ch.get("submitted_at_utc") or ch.get("evaluated_date") or "")[:10]

        # 读取或首次固化正式对照基线快照（一旦已持久化 locked_formal_baseline_by_opponent，绝不随新自测场重算！）
        persisted_locks: dict[str, dict[str, Any]] = ch.get("locked_formal_baseline_by_opponent") or {}
        final_locks: dict[str, dict[str, Any]] = {}
        pair_drops: dict[str, float] = {}

        third_party_opps = [
            vid
            for vid in sorted(THIRD_PARTY_VENDOR_IDS)
            if scores.get(vid) is not None and vid not in sub_aff
        ]
        for opp in third_party_opps:
            if opp in persisted_locks and persisted_locks[opp].get("baseline_ready") is True:
                snap = copy.deepcopy(persisted_locks[opp])
            else:
                snap = _snapshot_formal_cell_baseline(
                    formal_matches,
                    opponent_id=opp,
                    primary_hub=hub,
                    cutoff_date=cutoff_d if ISO_DATE_RE.match(cutoff_d) else None,
                )
            final_locks[opp] = snap
            if snap.get("baseline_ready") and snap.get("locked_formal_mean_gap") is not None:
                ch_gap = sx - float(scores[opp])
                pair_drops[opp] = round(float(snap["locked_formal_mean_gap"]) - ch_gap, 4)

        ch["locked_formal_baseline_by_opponent"] = final_locks
        ch["paired_drops_by_opponent"] = pair_drops

        # 判定是否进入预警统计池
        not_counted_reason = ""
        if not is_realname:
            not_counted_reason = "匿名或未核实实名身份（公开展示报告与原稿，不计入预警均值防灌水）"
        elif is_org_aff:
            not_counted_reason = "提交方与千里马或喜鹊存在关联（公开展示，不计入预警均值防稀释）"
        elif bool(ch.get("requires_peer_comparison", False)):
            not_counted_reason = "含同场相对排位给分条款（参评家数影响分值，公开展示但不与五家正式场跨场合并预警）"
        elif not pair_drops:
            not_counted_reason = f"对应（第三方对照产品 + {hub}）格子的正式榜独立盲评基线尚未满 {MIN_FORMAL_BASELINE_PER_CELL} 场（公开展示，暂不计入预警）"
        else:
            m_key = _extract_month_key(str(ch.get("submitted_at_utc") or ch.get("evaluated_date") or ""))
            if submitter_month_counts[(sub_id, m_key)] >= MAX_COUNTED_PER_SUBMITTER_PER_MONTH:
                not_counted_reason = (
                    f"同一提交方 ({sub_name}) 当月 ({m_key}) 计入预警场数已达上限 {MAX_COUNTED_PER_SUBMITTER_PER_MONTH} 场（公开展示，超额不重复计入）"
                )
            else:
                submitter_month_counts[(sub_id, m_key)] += 1

        if not not_counted_reason:
            c_drop = round(statistics.mean(pair_drops.values()), 4)
            ch["status"] = "accepted_counted"
            ch["counted_in_warning"] = True
            ch["challenge_mean_drop"] = c_drop
            ch["not_counted_reason"] = ""
            counted_drops.append(c_drop)
        else:
            ch["status"] = "accepted_display_only"
            ch["counted_in_warning"] = False
            ch["challenge_mean_drop"] = round(statistics.mean(pair_drops.values()), 4) if pair_drops else None
            ch["not_counted_reason"] = not_counted_reason

        s_entry = by_submitter_summary.setdefault(
            sub_id,
            {
                "submitter_id": sub_id,
                "submitter_display_name": sub_name,
                "verified_realname": is_realname,
                "affiliated_with_organizer": is_org_aff,
                "accepted_count": 0,
                "counted_in_warning_count": 0,
            },
        )
        s_entry["accepted_count"] += 1
        if ch["counted_in_warning"]:
            s_entry["counted_in_warning_count"] += 1

        evaluated_rows.append(ch)

    counted_n = len(counted_drops)
    mean_drop = _round_1(statistics.mean(counted_drops)) if counted_n > 0 else 0.0
    warning_active = counted_n >= WARNING_MIN_COUNTED_CHALLENGES and mean_drop > WARNING_DROP_THRESHOLD

    latest_sample_date = None
    for r in reversed(evaluated_rows):
        if r.get("status") in {"accepted_counted", "accepted_display_only"}:
            d_cand = str(r.get("evaluated_date") or r.get("submitted_at_utc") or "")[:10]
            if d_cand:
                latest_sample_date = d_cand
                break

    if warning_active:
        badge_text = f"外部挑战分差背离警示（计入 {counted_n} 场 · 平均回落 {mean_drop:.1f} 分）"
    elif accepted_total == 0:
        badge_text = "外部独立挑战样本：0 场（尚无外部盲测样本）"
    else:
        badge_text = f"外部独立挑战样本：{accepted_total} 场（预警池 {counted_n}/{WARNING_MIN_COUNTED_CHALLENGES} 场）"

    return {
        "schema": "bidbench.external_challenges.v2",
        "rules_frozen_date": CHALLENGE_MIN_PUBLISHED_DATE,
        "min_formal_baseline_per_cell": MIN_FORMAL_BASELINE_PER_CELL,
        "max_counted_per_submitter_per_month": MAX_COUNTED_PER_SUBMITTER_PER_MONTH,
        "warning_min_counted_challenges": WARNING_MIN_COUNTED_CHALLENGES,
        "warning_drop_threshold": WARNING_DROP_THRESHOLD,
        "total_submitted": len(evaluated_rows),
        "accepted_total": accepted_total,
        "counted_in_warning_total": counted_n,
        "rejected_total": rejected_total,
        "voided_tampered_total": voided_total,
        "overall_mean_drop": mean_drop if counted_n > 0 else None,
        "warning_active": warning_active,
        "warning_semantics_note": (
            "警示仅代表外部自选新题样本中喜鹊相对第三方对照产品的平均分差较锁定正式基线回落超过 4.0 分，供用户选型核查参考，不自动暂停正式榜排名，亦不直接等同于已证实后台特供；后续主办方自测场次无法冲销该警示，仅新增合规外部挑战样本将平均回落拉回 <= 4.0 分内方可解除。"
        ),
        "homepage_badge_text": badge_text,
        "latest_accepted_sample_date": latest_sample_date,
        "by_submitter": list(by_submitter_summary.values()),
        "challenges": evaluated_rows,
    }


def apply_violation_ruling(
    *,
    violation_tier: str,
    challenges: list[dict[str, Any]],
    formal_matches: list[dict[str, Any]],
    target_id: str,
    reason: str,
    affected_from_date: str | None = None,
    affected_to_date: str | None = None,
    published_pool_ids: set[str] | None = None,
) -> dict[str, Any]:
    """按受影响范围执行三级对称违规处置（5 家同尺适用，挑战者造假绝不误伤正式榜）。"""
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ValueError("违规处置必须附公开可核查的裁定理由 (reason)！")

    ch_copy = copy.deepcopy(challenges)
    fm_copy = copy.deepcopy(formal_matches)
    suspended_rankings: list[dict[str, Any]] = []

    if violation_tier == "challenge_tampered":
        hit = False
        for c in ch_copy:
            if str(c.get("challenge_id") or "") == target_id:
                c["tamper_detected"] = True
                c["status"] = "voided_tampered"
                c["void_reason"] = clean_reason
                hit = True
        if not hit:
            raise KeyError(f"未找到待作废的外部挑战编号: {target_id}")
    elif violation_tier == "formal_submission_replaced":
        hit = False
        for fm in fm_copy:
            if str(fm.get("case_id") or "") == target_id:
                fm["voided"] = True
                fm["status"] = "voided_submission_replaced"
                fm["void_reason"] = clean_reason
                hit = True
        if not hit:
            raise KeyError(f"未找到受影响的正式场次编号: {target_id}")
    elif violation_tier == "systemic_cross_match_violation":
        if target_id not in ALL_OFFICIAL_VENDOR_IDS:
            raise ValueError(f"涉事产品 ID ({target_id}) 必须属于全部 5 家参评软件 {sorted(ALL_OFFICIAL_VENDOR_IDS)} 之一")
        suspended_rankings.append(
            {
                "vendor_id": target_id,
                "affected_from_date": affected_from_date or CHALLENGE_MIN_PUBLISHED_DATE,
                "affected_to_date": affected_to_date or "ongoing",
                "status": "ranking_suspended_for_affected_period",
                "reason": clean_reason,
            }
        )
    else:
        raise ValueError(f"未知的违规处置级别: {violation_tier}")

    active_formal = [fm for fm in fm_copy if not fm.get("voided")]
    ext_eval = evaluate_external_challenges(ch_copy, active_formal, published_pool_ids=published_pool_ids)
    return {
        "violation_tier": violation_tier,
        "target_id": target_id,
        "reason": clean_reason,
        "formal_matches": fm_copy,
        "active_formal_match_count": len(active_formal),
        "suspended_rankings": suspended_rankings,
        "external_challenges_summary": ext_eval,
    }
