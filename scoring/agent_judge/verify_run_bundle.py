#!/usr/bin/env python3
"""BidBench 极简离线零信任复核器（verify_run_bundle.py）。

独立复算与核验六项客观事实（零业务判断）：
1. 起跑锚点与交卷锁证指纹闭合（含喜鹊零免责校验）；
2. 加盐盲号承诺闭合；
3. 脱敏标书文本零品牌词与零前置免责页泄漏；
4. 独立沙盒物理会话 thread_id 唯一性与阶段完备性；
5. 评分项/否决项 1:1 双射、对称分母百分制重算、废标结果、名次与评分卡对账；
6. 原文逐字引文精确命中率（触发废标引文 100%，总引文 >= 90%）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scoring.agent_judge.doc_prep import DISCLAIMER_HEADER_RE, load_brand_redactor  # noqa: E402
from scoring.agent_judge.orchestrator import (  # noqa: E402
    REDACTION_JSON,
    assign_standard_ranks_with_disputes,
    compute_disqualification_outcome,
    compute_item_weighted_total,
    compute_pair_swing_amplitude_100,
    compute_symmetric_match_denominator,
    find_disputed_non_peer_items,
    find_unverifiable_whole_dq_ids,
    is_no_quote_placeholder,
    normalize_for_quote_match,
    round_score_100,
    sha256_bytes,
    validate_evaluation_bijection,
    validate_rubric_arithmetic,
    verify_quote_in_corpus,
)


def _extract_thread_id(jsonl_path: Path) -> str | None:
    if not jsonl_path.is_file():
        return None
    for ln in jsonl_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not ln.startswith("{"):
            continue
        try:
            ev = json.loads(ln)
        except Exception:
            continue
        tid = ev.get("thread_id") or ev.get("session_id") or (ev.get("thread") or {}).get("id")
        if tid:
            return str(tid)
    return None


def verify_bundle(out_dir: Path, *, min_quote_hit_rate: float = 90.0, case_dir: Path | None = None) -> dict[str, Any]:
    out_dir = out_dir.resolve()
    errors: list[str] = []

    sum_p = out_dir / "final_summary.json"
    if not sum_p.is_file():
        raise RuntimeError(f"缺少 final_summary.json: {sum_p}")
    summary = json.loads(sum_p.read_text(encoding="utf-8"))

    if summary.get("schema") == "bidbench.agent_judge.v2.halted":
        print(f"[HALTED VERIFIED] 材料不足熔断: {summary.get('reason')}")
        return {"halted": True, "summary": summary}

    rubric_p = out_dir / "stage_outputs" / "stage1_locked_rubric.json"
    bkey_p = out_dir / "private_blind_key.json"
    for p in (rubric_p, bkey_p):
        if not p.is_file():
            raise RuntimeError(f"缺少关键证据文件: {p}")

    locked_rubric = json.loads(rubric_p.read_text(encoding="utf-8"))
    if r_errs := validate_rubric_arithmetic(locked_rubric):
        errors.append(f"[评分表算术守恒失败] {r_errs}")

    # 1. 起跑锚点与 case_dir 跨场原件防掉包核验
    anchor_p = out_dir / "start-anchor.json"
    if anchor_p.is_file():
        anc = json.loads(anchor_p.read_text(encoding="utf-8"))
        if anc.get("case_id") and anc["case_id"] != summary.get("case_id"):
            errors.append(f"[start-anchor] case_id 不一致: {anc['case_id']} != {summary.get('case_id')}")
        if anc.get("tender_bundle_sha256") and summary.get("tender_sha256") and anc["tender_bundle_sha256"] != summary["tender_sha256"]:
            errors.append("[start-anchor] tender_sha256 不一致")
        anc_ag = anc.get("agents_md_sha256") or anc.get("skill_sha256")
        sum_ag = summary.get("agents_md_sha256") or summary.get("skill_sha256")
        if anc_ag and sum_ag and anc_ag != sum_ag:
            errors.append("[start-anchor] agents_md_sha256 不一致")
        if anc.get("locked_rubric_sha256") and summary.get("locked_rubric_sha256") and anc["locked_rubric_sha256"] != summary["locked_rubric_sha256"]:
            errors.append("[start-anchor] locked_rubric_sha256 不一致")

    blind_key = json.loads(bkey_p.read_text(encoding="utf-8"))
    recalc_commit = sha256_bytes(json.dumps({"salt_hex": blind_key["salt_hex"], "mapping": blind_key["mapping"]}, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    if recalc_commit != blind_key.get("commitment_sha256") or recalc_commit != summary.get("blind_key_commitment_sha256"):
        errors.append("[盲号承诺失真] private_blind_key commitment_sha256 校验失败")

    if case_dir is not None:
        cdir = Path(case_dir).resolve()
        cfg_p = cdir / "case-config.json"
        if cfg_p.is_file():
            cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
            if str(cfg.get("case_id") or "") != str(summary.get("case_id") or ""):
                errors.append(f"[跨场掉包拦截] case-config case_id != summary case_id")
        sl_p = cdir / "submissions-lock.json"
        if sl_p.is_file():
            sl = json.loads(sl_p.read_text(encoding="utf-8"))
            sl_map = {str(e.get("id") or e.get("vendor_id")): e for e in sl.get("entries", [])}
            for ent in blind_key["mapping"]:
                vid = ent["vendor_id"]
                if vid in sl_map and sl_map[vid].get("sha256") and sl_map[vid]["sha256"] != ent.get("submission_sha256"):
                    errors.append(f"[交卷指纹不符] {vid} blind_key sha256 != submissions-lock")

    for fe in summary.get("failed_contestants", []):
        if fe.get("vendor_id") == "xique" and not fe.get("has_formal_score", True):
            errors.append("[利益冲突免责违规] xique 未交卷严禁设为无分免责档")

    anon_ids = [e["anon_id"] for e in blind_key["mapping"]]
    anon_to_vendor = {e["anon_id"]: e["vendor_id"] for e in blind_key["mapping"]}

    # 2. 独立物理会话 thread_id 唯一性核查
    logs_dir = out_dir / "logs"
    tids: list[str] = []
    for aid in anon_ids:
        for pat in (f"stage2_initial_{aid}.events.jsonl", f"stage3b_recheck_{aid}.events.jsonl"):
            tid = _extract_thread_id(logs_dir / pat)
            if not tid:
                errors.append(f"[会话日志缺失] 无法提取有效 thread_id: {pat}")
            else:
                tids.append(tid)
    if len(tids) != len(set(tids)):
        errors.append(f"[会话复用拦截] 检测到重复 thread_id，破坏物理盲评隔离")

    # 3. 脱敏文本零品牌词/免责页核查 + 加载各卷语料
    brand_pats, _, _ = load_brand_redactor(REDACTION_JSON)
    tender_allow = json.dumps(locked_rubric, ensure_ascii=False).lower()
    t_txt = out_dir / "prepared_materials" / "tender" / "tender_pages.txt"
    if t_txt.is_file():
        tender_allow += "\n" + t_txt.read_text(encoding="utf-8", errors="ignore").lower()

    corpora: dict[str, str] = {}
    stage2_by_aid: dict[str, dict[str, Any]] = {}
    stage3_by_aid: dict[str, dict[str, Any]] = {}
    for aid in anon_ids:
        sdir = out_dir / "prepared_materials" / "submissions" / aid
        p_txt = (sdir / "submission_pages.txt").read_text(encoding="utf-8")
        s_txt = (sdir / "submission_structured.txt").read_text(encoding="utf-8")
        for nm, txt in (("submission_pages.txt", p_txt), ("submission_structured.txt", s_txt)):
            for bp in brand_pats:
                for m in bp.finditer(txt):
                    if m.group(0).lower() not in tender_allow:
                        errors.append(f"[品牌泄漏] {aid}/{nm} 残留品牌词: {m.group(0)}")
                        break
            for ln in txt[:1800].splitlines():
                if DISCLAIMER_HEADER_RE.match(ln.strip()):
                    errors.append(f"[免责页泄漏] {aid}/{nm} 残留免责标题: {ln.strip()}")
                    break
        ocr_p = out_dir / "prepared_materials" / "media_ocr" / f"{aid}_media_ocr.txt"
        ocr_txt = ocr_p.read_text(encoding="utf-8") if ocr_p.is_file() else ""
        corpora[aid] = normalize_for_quote_match(p_txt + "\n" + s_txt + "\n" + ocr_txt)

        s2_p = out_dir / "stage_outputs" / f"stage2_initial_{aid}.json"
        if s2_p.is_file():
            stage2_by_aid[aid] = json.loads(s2_p.read_text(encoding="utf-8"))
        s3_p = out_dir / "stage_outputs" / f"stage3_final_{aid}.json"
        if not s3_p.is_file():
            errors.append(f"[产物缺失] 缺少 stage3_final_{aid}.json")
            continue
        s3_obj = json.loads(s3_p.read_text(encoding="utf-8"))
        try:
            validate_evaluation_bijection(s3_obj, locked_rubric, f"Verify-{aid}")
        except Exception as exc:
            errors.append(f"[双射校验失败] {exc}")
        stage3_by_aid[aid] = s3_obj

    # 4. 重算对称分母、总分、废标与严格引文命中率
    tech_max = float(locked_rubric["scorable_technical_max_score"])
    common_denom = compute_symmetric_match_denominator({a: stage3_by_aid[a]["final_item_evaluations"] for a in stage3_by_aid}, locked_rubric)
    dq_eval_ids = {d["rule_id"] for d in locked_rubric["disqualification_rules"] if d.get("included_in_eval", True)}
    sb_map = {r["anon_id"]: r for r in summary.get("scoreboard", [])}
    recalc_s100: dict[str, float] = {}

    for aid in anon_ids:
        if aid not in stage3_by_aid or aid not in sb_map:
            errors.append(f"[榜单漏项] {aid} 未完整出现在 stage3_final 与 scoreboard")
            continue
        s3 = stage3_by_aid[aid]
        row = sb_map[aid]
        earned, _ = compute_item_weighted_total(s3["final_item_evaluations"], locked_rubric)
        denom = common_denom if common_denom > 0 else tech_max
        s100 = round_score_100((earned / denom * 100.0) if denom > 0 else 0.0)
        recalc_s100[aid] = s100
        if abs(earned - float(row["technical_score"])) > 0.02 or abs(s100 - float(row["score_100"])) > 0.05:
            errors.append(f"[算分对账失败] {aid}: 重算 ({earned}/{s100}) != summary ({row['technical_score']}/{row['score_100']})")

        _, whole_ids = compute_disqualification_outcome(s3["final_disqualification_checks"], locked_rubric)
        unv_ids = find_unverifiable_whole_dq_ids(s3["final_disqualification_checks"], locked_rubric)
        if len(whole_ids) != int(row["disqualified_clause_count"]) or len(unv_ids) != int(row.get("unverifiable_disqualification_count", 0)):
            errors.append(f"[废标计数不符] {aid}: 重算 triggered={len(whole_ids)} unv={len(unv_ids)} != summary")
        exp_pass = (not whole_ids) and (not unv_ids)
        if bool(row.get("substantive_pass")) != exp_pass:
            errors.append(f"[过审标志不符] {aid}: 预期 substantive_pass={exp_pass}")

        # 严格引文回查
        corpus = corpora[aid]
        tot_q, hit_q = 0, 0
        for it in s3["final_item_evaluations"]:
            for eq in it.get("evidence_quotes", []):
                qs = (eq.get("verbatim_quote") or "").strip()
                if not is_no_quote_placeholder(qs):
                    tot_q += 1
                    hit_q += int(verify_quote_in_corpus(qs, corpus))
        for ar in s3.get("audit_results", []):
            if ar.get("applicable"):
                qs = (ar.get("verbatim_quote") or "").strip()
                if not is_no_quote_placeholder(qs):
                    tot_q += 1
                    hit_q += int(verify_quote_in_corpus(qs, corpus))
        for dq in s3.get("final_disqualification_checks", []):
            if dq["rule_id"] not in dq_eval_ids:
                continue
            qd = (dq.get("evidence_quote") or "").strip()
            if not is_no_quote_placeholder(qd):
                tot_q += 1
                ok = verify_quote_in_corpus(qd, corpus)
                hit_q += int(ok)
                if dq.get("status") == "triggered" and not ok:
                    errors.append(f"[否决引文失真] {aid} {dq['rule_id']} 引文未在原文精确命中")
        hit_rate = (hit_q / tot_q * 100.0) if tot_q else 100.0
        if hit_rate < min_quote_hit_rate:
            errors.append(f"[引文命中率不达标] {aid}: {hit_q}/{tot_q} ({hit_rate:.1f}% < {min_quote_hit_rate}%)")

        # 核对单厂商 scorecard.json
        sc_p = out_dir / "contestant_scorecards" / f"{anon_to_vendor[aid]}_scorecard.json"
        if not sc_p.is_file():
            errors.append(f"[评分卡缺失] {sc_p.name}")
        else:
            sc_obj = json.loads(sc_p.read_text(encoding="utf-8"))
            if abs(float(sc_obj["score_100"]) - s100) > 0.05 or int(sc_obj["disqualified_clause_count"]) != len(whole_ids):
                errors.append(f"[评分卡数值不符] {sc_p.name}")

    # 5. 名次与近分争议漏审检查
    min_step = float(locked_rubric.get("min_nonzero_tier_step", 0.5) or 0.5)
    th = max(2.0, round((min_step / tech_max * 100.0) if tech_max > 0 else 2.0, 2))
    dp_recs = summary.get("dispute_rechecks", [])
    if len(recalc_s100) == len(anon_ids):
        exp_ranks, _ = assign_standard_ranks_with_disputes(recalc_s100, dp_recs, th)
        for aid, rk in exp_ranks.items():
            if int(sb_map[aid]["rank"]) != rk:
                errors.append(f"[名次不一致] {aid}: 预期第 {rk} 名，summary 记载第 {sb_map[aid]['rank']} 名")
        clusters = [(sc, sorted(a for a in anon_ids if abs(recalc_s100[a] - sc) < 1e-6)) for sc in sorted(set(recalc_s100.values()), reverse=True)]
        dp_pairs = {(tuple(sorted(d["upper_cluster"])), tuple(sorted(d["lower_cluster"]))) for d in dp_recs}
        for ci in range(len(clusters) - 1):
            hi_sc, hi_m = clusters[ci]
            lo_sc, lo_m = clusters[ci + 1]
            gap = round(hi_sc - lo_sc, 2)
            sw = compute_pair_swing_amplitude_100(hi_m, lo_m, stage2_by_aid, stage3_by_aid, locked_rubric, common_denom=common_denom) if stage2_by_aid else 0.0
            diff_iids = find_disputed_non_peer_items(hi_m + lo_m, stage2_by_aid, stage3_by_aid, locked_rubric)
            if gap > 0 and (gap <= th or sw >= gap) and diff_iids and (tuple(hi_m), tuple(lo_m)) not in dp_pairs:
                errors.append(f"[漏审近分/摇摆争议] {hi_m} vs {lo_m} (gap={gap}, th={th}, swing={sw})")

    if errors:
        raise RuntimeError("离线零信任核验未通过：\n - " + "\n - ".join(errors))

    print(f"[ALL PASSED] 已核验 {len(tids)} 个独立物理会话、加盐盲号承诺、零品牌泄漏、加权算分与严格引文门禁 100% 通过！")
    return {"verified": True, "checked_sessions": len(tids), "scoreboard_count": len(anon_ids)}


def main() -> None:
    ap = argparse.ArgumentParser(description="BidBench 极简离线零信任复核器")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--case-dir", default=None)
    ap.add_argument("--min-quote-hit-rate", type=float, default=90.0)
    args = ap.parse_args()
    verify_bundle(Path(args.out_dir), min_quote_hit_rate=args.min_quote_hit_rate, case_dir=Path(args.case_dir) if args.case_dir else None)


if __name__ == "__main__":
    main()
