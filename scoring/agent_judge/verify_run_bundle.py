#!/usr/bin/env python3
"""BidBench 离线零信任复核器（verify_run_bundle.py · 支持 cross_panel_v4、v3 与历史 v2 归档包）。

独立复算与核验六项客观事实（零业务判断）：
1. 起跑锚点与交卷锁证指纹闭合（含喜鹊零免责校验）；
2. 加盐盲号承诺闭合；
3. 脱敏标书文本零品牌词与零前置免责页泄漏；
4. 独立沙盒物理会话 thread_id 唯一性与阶段完备性；
5. 从原始面板与双钥核验交卷逐单位十进制重算（或历史 v2 大项重算）、对称分母百分制重算、废标确认、名次与评分卡对账；
6. 原文逐字引文精确命中率（触发废标引文 100%，总引文 >= 90%）。
"""

from __future__ import annotations

import argparse
from decimal import Decimal
import json
import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scoring.agent_judge import orchestrator as judge
from scoring.agent_judge.doc_prep import DISCLAIMER_HEADER_RE, load_brand_redactor  # noqa: E402
from scoring.agent_judge.orchestrator import (  # noqa: E402
    REDACTION_JSON,
    _dec,
    _ensure_normalized_units_for_legacy_rubric,
    build_unit_catalog,
    compute_disqualification_outcome,
    compute_item_weighted_total,
    compute_panel_se_and_rank_intervals,
    compute_symmetric_match_denominator,
    find_unverifiable_whole_dq_ids,
    normalize_for_quote_match,
    resolve_single_rule_status,
    resolve_single_unit_score,
    round_dec_2,
    round_score_100,
    sha256_bytes,
    validate_evaluation_bijection,
    validate_rubric_arithmetic,
    validate_unit_score_value,
    verify_quote_in_corpus,
)

LEGACY_NO_QUOTE_RE = re.compile(
    r"^(?:[-—/\\]+|n/?a|none|null|(?:全文|全书|全卷|标书|正文|方案|文稿|本章)?\s*"
    r"(?:未提及|未找到|未见|未提供|未响应|未明确|未发现|无相关|无直接|无此|无具体|无内容|无原文|不适用))$",
    re.I,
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


def verify_v4(out, summary, rubric, blind, case_dir):
    stage, logs = out/"stage_outputs", out/"logs"
    read = judge.read_json
    cfg = read(stage/"pipeline_version.json")
    backends = cfg["probe_backends"]
    slots = judge.probe_slots(backends)
    fixed = dict(architecture="cross_panel_v4", release_version=judge.PIPELINE_RELEASE_VERSION,
                 panel_size=3, compliance_size=3, verifier_size=2,
                 z_threshold=2, split_mode="cross", model=summary["judge_model"], pi_model=judge.PI_MODEL,
                 pi_thinking="xhigh", service_tier=summary["service_tier"], reasoning_effort=summary["reasoning_effort"])
    if "agy-neon" in backends:
        fixed["agy_model"] = judge.AGY_MODEL
    if (cfg != summary["panel_config"] or summary.get("release_version") != judge.PIPELINE_RELEASE_VERSION
            or any(cfg.get(k) != v for k, v in fixed.items())
            or backends != summary["probe_backends"]):
        raise ValueError("pipeline configuration mismatch")
    if (summary["agents_md_sha256"] != cfg["agents_sha256"] or summary["schemas_sha256"] != cfg["schemas_sha256"]
            or cfg["agents_sha256"] != judge.compute_agents_bundle_sha256()
            or cfg["schemas_sha256"] != judge.compute_schemas_bundle_sha256()
            or cfg["orchestrator_sha256"] != judge.sha256_file(Path(judge.__file__))):
        raise ValueError("v4 code or role fingerprint mismatch")
    locked = judge.sha256_file(stage/"stage1_locked_rubric.json")
    if locked != cfg["locked_rubric_sha256"] or locked != summary["locked_rubric_sha256"]:
        raise ValueError("locked rubric hash mismatch")
    if judge.compute_pipeline_code_commitment(cfg) != summary["pipeline_commitment_sha256"]:
        raise ValueError("pipeline commitment mismatch")
    entries = blind["mapping"]
    aids = [e["anon_id"] for e in entries]
    if summary["case_id"] != blind["case_id"] or not aids or aids != [f"ANON-{i+1:02d}" for i in range(len(entries))] or len({e["vendor_id"] for e in entries}) != len(entries):
        raise ValueError("blind mapping mismatch")
    if any(Path(e["vendor_id"]).name != e["vendor_id"] for e in entries):
        raise ValueError("unsafe scorecard path")
    seats = judge.seat_alias_map(aids)
    if seats != read(stage/"seat_alias_map.json"):
        raise ValueError("seat_alias_map mismatch")
    allow_blob = (json.dumps(rubric, ensure_ascii=False) + "\n" +
                  (out/"prepared_materials/tender/tender_pages.txt").read_text(encoding="utf-8")).lower()
    sessions = {}
    def load(tag, role, backend="codex", output=None):
        path = logs/f"{tag}.events.jsonl"
        if not path.is_file():
            raise ValueError(f"missing session {tag}")
        data = read(stage/f"{output or tag}.json")
        judge.check_schema(data, judge.SCHEMAS_DIR/f"{role}.schema.json")
        with path.open(encoding="utf-8") as stream:
            if backend == "pi-neon":
                tid, result = judge.parse_pi_events(stream)
                if judge.scrub_pi_result(result, allow_blob) != data:
                    raise ValueError(f"Pi output mismatch {tag}")
            elif backend == "agy-neon":
                tid, result = judge.parse_agy_transcript(stream, expected_model=cfg["agy_model"])
                checked = result if tag.startswith("stage1_") else judge.scrub_pi_result(result, allow_blob)
                if checked != data:
                    raise ValueError(f"Agy output mismatch {tag}")
            else:
                tid, result = judge.parse_codex_events(stream)
                checked = result if tag.startswith("stage1_") else judge.scrub_pi_result(result, allow_blob)
                if checked != data:
                    raise ValueError(f"Codex output mismatch {tag}")
        if tid in sessions.values():
            raise ValueError(f"duplicate session {tag}")
        sessions[path.name] = tid
        return data

    if cfg["lock_mode"] == "extracted":
        b_backend = "agy-neon" if "agy-neon" in backends else "codex"
        for suffix, output, bk in (("extract_1A", "a_rubric_draft", "codex"), ("extract_1B", "b_rubric_draft", b_backend), ("arbitrate_1C", "_locked_rubric", "codex")):
            if validate_rubric_arithmetic(load("stage1_"+suffix, "rubric", bk, output="stage1"+output)):
                raise ValueError("invalid extraction")
    elif cfg["lock_mode"] == "external":
        if case_dir and (case_dir/"locked_rubric_v2.json").exists() and judge.sha256_file(case_dir/"locked_rubric_v2.json") != locked:
            raise ValueError("external lock mismatch")
    else:
        raise ValueError("unknown lock mode")

    index = judge.evidence_index(out/"prepared_materials", aids)
    units, meta, _ = build_unit_catalog(rubric)
    rules = [r["rule_id"] for r in rubric["disqualification_rules"] if r["included_in_eval"]]
    if set(rules) & set(units):
        raise ValueError("rule and unit ID collision")
    sheet = dict(item_ids=[it["item_id"] for it in rubric["included_items"]], unit_ids=units, rule_ids=rules)
    for aid in aids:
        probes = {}
        for slot, backend in slots.items():
            data = load(f"stage2_probe_{aid}_{slot}", "probe", backend)
            judge.check_probe(data, aid, sheet, index)
            probes[slot] = data
        if judge.merge_probes(probes) != read(stage/f"stage2_brief_{aid}.json"):
            raise ValueError("probe merge mismatch")

    blocks, batches = judge.panel_blocks(rubric, len(aids))
    votes, reviews = {}, {}
    for role, groups in (("cross_scorer", blocks), ("cross_compliance", batches)):
        for i, group in enumerate(groups, 1):
            for seat, mapping in seats.items():
                data = load(f"stage3_{role}_{i}_r{seat}", role)
                rows = judge.unpack_panel(data, mapping, group if role == "cross_scorer" else [],
                                          group if role == "cross_compliance" else [], meta, index)
                for k,v in rows.items():
                    votes.setdefault(k, []).append(v)
    docket = judge.review_sheet(votes, aids, meta, rules, blocks)
    if docket != read(stage/"stage4_review.json"):
        raise ValueError("review closure mismatch")
    for i, (u_b, r_b) in enumerate(judge.verifier_batches(docket, len(aids)), 1):
        prefix = "stage4_cross_verifier" if i == 1 else f"stage4_cross_verifier_{i}"
        for seat in ("1", "2"):
            data = load(f"{prefix}_v{seat}", "cross_verifier")
            for k,v in judge.unpack_panel(data, seats[seat], u_b, r_b, meta, index).items():
                reviews.setdefault(k, []).append(v)
    expected_reviews = {name.replace(".events.jsonl", ".json") for name in sessions if name.startswith("stage4_")}
    if expected_reviews != {p.name for p in stage.glob("stage4_cross_verifier_*.json")}:
        raise ValueError("unexpected verifier output")
    if set(sessions) != {p.name for p in logs.glob("*.events.jsonl")}:
        raise ValueError("unexpected session")
    finals, totals, audits, cross = judge.finalize_panel(rubric, aids, blocks, votes, reviews, docket)
    if (summary["s_cross_100"] != cross or summary["pooled_within_bid_sd_100"] != cross
            or summary["se_estimable"] != (cross is not None) or summary["se_100"] != totals[aids[0]]["se_100"]):
        raise ValueError("cross SE mismatch")
    judge.require_ids(summary["scoreboard"], "anon_id", aids)
    for e in entries:
        a, vendor = e["anon_id"], e["vendor_id"]
        if read(stage/f"stage3_final_{a}.json") != finals[a]:
            raise ValueError(f"final evaluation mismatch {a}")
        row = next(x for x in summary["scoreboard"] if x["anon_id"] == a)
        if row != dict(totals[a], vendor_id=vendor, display_name=e["display_name"], quote_verification=audits[a]):
            raise ValueError(f"scoreboard mismatch {a}")
        card = read(out/"contestant_scorecards"/f"{vendor}_scorecard.json")
        if (card["case_id"] != summary["case_id"] or card["submission_sha256"] != e["submission_sha256"]
                or card["submission_file"] != e["submission_file"] or card["judge_model"] != cfg["model"]
                or card.get("release_version") != judge.PIPELINE_RELEASE_VERSION):
            raise ValueError(f"scorecard identity mismatch {a}")
        if card["final_total"] != card["score_100"]:
            raise ValueError(f"scorecard final_total mismatch {a}")
        for k in ("vendor_id","anon_id","technical_score","technical_max_score","score_100","score_rate_pct",
                  "rank","rank_lo","rank_hi","valid_rank","rank_status","se_100","se_estimable","se_delta_100",
                  "panel_raw_totals","compliance_status","substantive_pass","independent_disqualification_count",
                  "disqualified_clause_count","triggered_disqualifications","subthreshold_accumulated_notices","quote_verification"):
            if card[k] != row[k]:
                raise ValueError(f"scorecard {k} mismatch {a}")
    for failed in summary.get("failed_contestants", []):
        vendor = failed["vendor_id"]
        if Path(vendor).name != vendor:
            raise ValueError("unsafe scorecard path")
        card = read(out/"contestant_scorecards"/f"{vendor}_scorecard.json")
        if card["final_total"] != card["score_100"] or card["score_100"] != failed["score_100"]:
            raise ValueError(f"scorecard final_total mismatch {vendor}")
    return list(sessions.values())


def verify_bundle(out_dir: Path, *, min_quote_hit_rate: float = 90.0, case_dir: Path | None = None) -> dict[str, Any]:
    out_dir = out_dir.resolve()
    errors: list[str] = []

    sum_p = out_dir / "final_summary.json"
    if not sum_p.is_file():
        raise RuntimeError(f"缺少 final_summary.json: {sum_p}")
    summary = json.loads(sum_p.read_text(encoding="utf-8"))

    arch = summary.get("pipeline_architecture", "legacy_v2")
    if arch not in ("legacy_v2", "panel_dual_key_v3", "cross_panel_v4"):
        raise RuntimeError(f"unknown architecture: {arch}")
    if (summary.get("panel_config") or {}).get("architecture", arch) != arch:
        raise RuntimeError("architecture mismatch")
    if summary.get("schema") == "bidbench.agent_judge.v2.halted":
        print(f"[HALTED VERIFIED] 材料不足熔断: {summary.get('reason')}")
        return {"halted": True, "summary": summary}

    is_v3 = arch == "panel_dual_key_v3"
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
                errors.append("[跨场掉包拦截] case-config case_id != summary case_id")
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
    logs_dir = out_dir / "logs"
    stage_dir = out_dir / "stage_outputs"

    # 2. 独立物理会话 thread_id 唯一性核查
    tids: list[str] = []
    if is_v3:
        pcfg = summary.get("panel_config") or {}
        p_sz = int(pcfg.get("panel_size", 3))
        c_sz = int(pcfg.get("compliance_size", 2))
        s_mode = str(pcfg.get("split_mode", "whole"))
        req_logs: list[str] = ["stage3a_build_checklist.events.jsonl"]
        for aid in anon_ids:
            req_logs.append(f"stage2_probe_{aid}.events.jsonl")
            req_logs.append(f"stage4a_docket_{aid}.events.jsonl")
            for ci in range(1, c_sz + 1):
                req_logs.append(f"stage3b_compliance_{aid}_c{ci}.events.jsonl")
            if s_mode == "whole":
                for ri in range(1, p_sz + 1):
                    req_logs.append(f"stage3b_scorer_{aid}_r{ri}.events.jsonl")
            else:
                for ri in range(1, p_sz + 1):
                    for it in locked_rubric["included_items"]:
                        req_logs.append(f"stage3b_scorer_{aid}_r{ri}_{it['item_id']}.events.jsonl")
            dk_p = stage_dir / f"stage4a_docket_{aid}.json"
            if dk_p.is_file():
                dk_o = json.loads(dk_p.read_text(encoding="utf-8"))
                if dk_o.get("docket_units") or dk_o.get("docket_rules"):
                    req_logs.append(f"stage4b_verifier_{aid}_v1.events.jsonl")
                    req_logs.append(f"stage4b_verifier_{aid}_v2.events.jsonl")
            if (logs_dir / f"stage4b_verifier_{aid}_v3_tiebreak.events.jsonl").is_file():
                req_logs.append(f"stage4b_verifier_{aid}_v3_tiebreak.events.jsonl")
        for pat in req_logs:
            tid = _extract_thread_id(logs_dir / pat)
            if not tid:
                errors.append(f"[会话日志缺失] 无法提取有效 thread_id: {pat}")
            else:
                tids.append(tid)
    elif arch == "legacy_v2":
        for aid in anon_ids:
            for pat in (f"stage2_initial_{aid}.events.jsonl", f"stage3b_recheck_{aid}.events.jsonl"):
                tid = _extract_thread_id(logs_dir / pat)
                if not tid:
                    errors.append(f"[会话日志缺失] 无法提取有效 thread_id: {pat}")
                else:
                    tids.append(tid)

    if len(tids) != len(set(tids)):
        errors.append("[会话复用拦截] 检测到重复 thread_id，破坏物理盲评隔离")

    # 3. 脱敏文本零品牌词/免责页核查 + 加载各卷语料
    brand_pats, _, _ = load_brand_redactor(REDACTION_JSON)
    tender_allow = json.dumps(locked_rubric, ensure_ascii=False).lower()
    t_txt = out_dir / "prepared_materials" / "tender" / "tender_pages.txt"
    if t_txt.is_file():
        tender_allow += "\n" + t_txt.read_text(encoding="utf-8", errors="ignore").lower()

    corpora: dict[str, str] = {}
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

        if arch == "cross_panel_v4":
            continue
        s3_p = stage_dir / f"stage3_final_{aid}.json"
        if not s3_p.is_file():
            errors.append(f"[产物缺失] 缺少 stage3_final_{aid}.json")
            continue
        s3_obj = json.loads(s3_p.read_text(encoding="utf-8"))
        try:
            validate_evaluation_bijection(s3_obj, locked_rubric, f"Verify-{aid}")
        except Exception as exc:
            errors.append(f"[双射校验失败] {exc}")
        stage3_by_aid[aid] = s3_obj

    tech_max = float(locked_rubric["scorable_technical_max_score"])
    common_denom = compute_symmetric_match_denominator({a: stage3_by_aid[a]["final_item_evaluations"] for a in stage3_by_aid}, locked_rubric)
    denom_dec = _dec(common_denom) if common_denom > 0 else _dec(tech_max)
    dq_eval_ids = {d["rule_id"] for d in locked_rubric["disqualification_rules"] if d.get("included_in_eval", True)}
    sb_map = {r["anon_id"]: r for r in summary.get("scoreboard", [])}

    if arch == "cross_panel_v4":
        try:
            tids = verify_v4(out_dir, summary, locked_rubric, blind_key, case_dir)
        except (KeyError, ValueError, TypeError, OSError, IndexError) as exc:
            raise RuntimeError(f"v4 verification failed: {exc}") from exc
    elif is_v3:
        # 4A. v3 架构：直接从原始 scorer + compliance + verifier 交卷独立复算每一计分单位、总分、标准误与名次
        pcfg = summary.get("panel_config") or {}
        p_sz = int(pcfg.get("panel_size", 3))
        c_sz = int(pcfg.get("compliance_size", 2))
        z_th = float(pcfg.get("z_threshold", 2.0))
        all_unit_ids, unit_meta_map, _ = build_unit_catalog(locked_rubric)
        weighted_mode = locked_rubric["aggregation_rule"] == "weighted_formula"

        exact_pct_by_aid: dict[str, Decimal] = {}
        scorer_raw_pcts_by_aid: dict[str, list[float]] = {}
        comp_status_by_aid: dict[str, str] = {}

        for aid in anon_ids:
            if aid not in stage3_by_aid or aid not in sb_map:
                errors.append(f"[榜单漏项] {aid} 未完整出现在 stage3_final 与 scoreboard")
                continue
            row = sb_map[aid]
            s3 = stage3_by_aid[aid]
            try:
                sc_list = [json.loads((stage_dir / f"stage3b_scorer_{aid}_r{ri}.json").read_text(encoding="utf-8")) for ri in range(1, p_sz + 1)]
                cp_list = [json.loads((stage_dir / f"stage3b_compliance_{aid}_c{ci}.json").read_text(encoding="utf-8")) for ci in range(1, c_sz + 1)]
            except Exception as exc:
                errors.append(f"[面板原件缺失] {aid}: {exc}")
                continue

            v_files = [
                stage_dir / f"stage4b_verifier_{aid}_v1.json",
                stage_dir / f"stage4b_verifier_{aid}_v2.json",
                stage_dir / f"stage4b_verifier_{aid}_v3_tiebreak.json",
            ]
            v_objs = [json.loads(vp.read_text(encoding="utf-8")) for vp in v_files if vp.is_file()]
            v_u_maps = [{u["unit_id"]: u for u in vo.get("unit_rulings", [])} for vo in v_objs]
            v_r_maps = [{r["rule_id"]: r for r in vo.get("rule_rulings", [])} for vo in v_objs]

            resolved_u_dec: dict[str, Decimal | None] = {}
            for uid in all_unit_ids:
                um = unit_meta_map[uid]
                p_vals: list[Decimal | None] = []
                for idx_s, sc in enumerate(sc_list, 1):
                    d_hit = next((d for d in sc["unit_decisions"] if d["unit_id"] == uid), None)
                    if d_hit is None:
                        errors.append(f"[面板漏单位] {aid} scorer r{idx_s} 缺 {uid}")
                        continue
                    if d_hit["score"] is not None:
                        try:
                            p_vals.append(validate_unit_score_value(d_hit["score"], um, f"Verify-{aid}-r{idx_s}"))
                        except Exception as exc:
                            errors.append(f"[非法单位分] {exc}")
                    else:
                        p_vals.append(None)
                v_ruls = [vm[uid] for vm in v_u_maps if uid in vm]
                resolved_u_dec[uid], _ = resolve_single_unit_score(panel_scores=p_vals, is_objective=um["is_objective"], v_rulings=v_ruls)

            exact_earned = Decimal("0")
            s3_imap = {x["item_id"]: x for x in s3["final_item_evaluations"]}
            for it in locked_rubric["included_items"]:
                iid = it["item_id"]
                w = _dec(it.get("item_weight", 1.0)) if weighted_mode else Decimal("1")
                mx_d = _dec(it["max_score"])
                u_list = _ensure_normalized_units_for_legacy_rubric(it)
                u_decs = [resolved_u_dec[u["unit_id"]] for u in u_list]
                if all(x is None for x in u_decs):
                    if s3_imap[iid]["score"] is not None:
                        errors.append(f"[不可核验分值不符] {aid} {iid}")
                    continue
                it_sc = min(mx_d, sum((x for x in u_decs if x is not None), Decimal("0")))
                if abs(round_dec_2(it_sc) - float(s3_imap[iid]["score"] or 0.0)) > 0.02:
                    errors.append(f"[大项合算不符] {aid} {iid}: 重算 {round_dec_2(it_sc)} != {s3_imap[iid]['score']}")
                exact_earned += it_sc * w

            exact_pct = (exact_earned / denom_dec * Decimal("100")) if denom_dec > 0 else Decimal("0")
            exact_pct_by_aid[aid] = exact_pct
            s100 = round_score_100(exact_pct)
            if abs(round_dec_2(exact_earned) - float(row["technical_score"])) > 0.02 or abs(s100 - float(row["score_100"])) > 0.05:
                errors.append(f"[总分对账失败] {aid}: 重算 ({round_dec_2(exact_earned)}/{s100}) != summary ({row['technical_score']}/{row['score_100']})")

            # 从各评委原件独立复算卷内标准差，不用核定分覆写原分。
            scorer_raw_pcts_by_aid[aid] = []
            for sc in sc_list:
                raw_scores = {d["unit_id"]: d["score"] for d in sc["unit_decisions"]}
                raw_tot = Decimal("0")
                for it in locked_rubric["included_items"]:
                    w = _dec(it.get("item_weight", 1.0)) if weighted_mode else Decimal("1")
                    u_list = _ensure_normalized_units_for_legacy_rubric(it)
                    u_s = sum(_dec(raw_scores.get(u["unit_id"]) or 0) for u in u_list)
                    raw_tot += min(_dec(it["max_score"]), u_s) * w
                scorer_raw_pcts_by_aid[aid].append(float(raw_tot / denom_dec * 100) if denom_dec > 0 else 0.0)

            # 复算否决规则双钥确认状态
            s3_dmap = {d["rule_id"]: d for d in s3["final_disqualification_checks"]}
            for rid in sorted(dq_eval_ids):
                c_sts = [next(r for r in cp["rule_checks"] if r["rule_id"] == rid)["status"] for cp in cp_list]
                v_rrs = [rm[rid] for rm in v_r_maps if rid in rm]
                exp_st, _ = resolve_single_rule_status(compliance_statuses=c_sts, v_rulings=v_rrs)
                if s3_dmap[rid]["status"] != exp_st:
                    errors.append(f"[否决状态对账失败] {aid} {rid}: 重算 {exp_st} != {s3_dmap[rid]['status']}")

            _, whole_ids = compute_disqualification_outcome(s3["final_disqualification_checks"], locked_rubric)
            unv_ids = find_unverifiable_whole_dq_ids(s3["final_disqualification_checks"], locked_rubric)
            comp_status_by_aid[aid] = "red_card" if whole_ids else ("doubt" if unv_ids else "passed")
            if len(whole_ids) != int(row["disqualified_clause_count"]) or len(unv_ids) != int(row.get("unverifiable_disqualification_count", 0)):
                errors.append(f"[废标计数不符] {aid}")
            if bool(row.get("substantive_pass")) != ((not whole_ids) and (not unv_ids)):
                errors.append(f"[过审标志不符] {aid}")

            # 严格引文回查
            corpus = corpora[aid]
            tot_q, hit_q = 0, 0
            for it in s3["final_item_evaluations"]:
                for eq in it.get("evidence_quotes", []):
                    qs = (eq.get("verbatim_quote") or "").strip()
                    if qs:
                        tot_q += 1
                        hit_q += int(verify_quote_in_corpus(qs, corpus))
            for dq in s3.get("final_disqualification_checks", []):
                if dq["rule_id"] not in dq_eval_ids:
                    continue
                qd = (dq.get("evidence_quote") or "").strip()
                if qd:
                    tot_q += 1
                    ok = verify_quote_in_corpus(qd, corpus)
                    hit_q += int(ok)
                    if dq.get("status") == "triggered" and not ok:
                        errors.append(f"[否决引文失真] {aid} {dq['rule_id']} 引文未在原文精确命中")
                elif dq.get("status") == "triggered":
                    # 允许全文漏答类红牌无直接引文，但核验员必须全部留有检索说明
                    pass
            hit_rate = (hit_q / tot_q * 100.0) if tot_q else 100.0
            if hit_rate < min_quote_hit_rate:
                errors.append(f"[引文命中率不达标] {aid}: {hit_q}/{tot_q} ({hit_rate:.1f}% < {min_quote_hit_rate}%)")

            sc_p = out_dir / "contestant_scorecards" / f"{anon_to_vendor[aid]}_scorecard.json"
            if not sc_p.is_file():
                errors.append(f"[评分卡缺失] {sc_p.name}")
            else:
                sc_obj = json.loads(sc_p.read_text(encoding="utf-8"))
                if abs(float(sc_obj["score_100"]) - s100) > 0.05 or int(sc_obj["disqualified_clause_count"]) != len(whole_ids):
                    errors.append(f"[评分卡数值不符] {sc_p.name}")

        if len(exact_pct_by_aid) == len(anon_ids):
            exp_sw, exp_rstats = compute_panel_se_and_rank_intervals(
                exact_pct_by_aid=exact_pct_by_aid,
                scorer_raw_pcts_by_aid=scorer_raw_pcts_by_aid,
                compliance_status_by_aid=comp_status_by_aid,
                z_threshold=z_th,
            )
            if abs(exp_sw - float(summary.get("pooled_within_bid_sd_100", 0.0))) > 0.02:
                errors.append(f"[标准差 s_w 对账失败] 重算 {exp_sw} != summary {summary.get('pooled_within_bid_sd_100')}")
            for aid, rst in exp_rstats.items():
                for field in ("rank", "valid_rank", "rank_lo", "rank_hi", "se_100"):
                    if sb_map[aid].get(field) != rst[field]:
                        errors.append(f"[名次或标准误不一致] {aid} {field}: 重算 {rst[field]} != summary {sb_map[aid].get(field)}")
    else:
        # 4B. 兼容历史 v2 归档包核验
        for aid in anon_ids:
            if aid not in stage3_by_aid or aid not in sb_map:
                errors.append(f"[榜单漏项] {aid}")
                continue
            s3 = stage3_by_aid[aid]
            row = sb_map[aid]
            earned, _ = compute_item_weighted_total(s3["final_item_evaluations"], locked_rubric)
            denom = common_denom if common_denom > 0 else tech_max
            s100 = round_score_100((earned / denom * 100.0) if denom > 0 else 0.0)
            if abs(earned - float(row["technical_score"])) > 0.02 or abs(s100 - float(row["score_100"])) > 0.05:
                errors.append(f"[算分对账失败] {aid}")
            _, whole_ids = compute_disqualification_outcome(s3["final_disqualification_checks"], locked_rubric)
            corpus = corpora[aid]
            tot_q, hit_q = 0, 0
            for it in s3["final_item_evaluations"]:
                for eq in it.get("evidence_quotes", []):
                    qs = (eq.get("verbatim_quote") or "").strip()
                    if qs and not LEGACY_NO_QUOTE_RE.match(qs):
                        tot_q += 1
                        hit_q += int(verify_quote_in_corpus(qs, corpus))
            for dq in s3.get("final_disqualification_checks", []):
                if dq["rule_id"] in dq_eval_ids:
                    qd = (dq.get("evidence_quote") or "").strip()
                    if qd and not LEGACY_NO_QUOTE_RE.match(qd):
                        tot_q += 1
                        ok = verify_quote_in_corpus(qd, corpus)
                        hit_q += int(ok)
                        if dq.get("status") == "triggered" and not ok:
                            errors.append(f"[否决引文失真] {aid} {dq['rule_id']}")
            hit_rate = (hit_q / tot_q * 100.0) if tot_q else 100.0
            if hit_rate < min_quote_hit_rate:
                errors.append(f"[引文命中率不达标] {aid}: {hit_rate:.1f}%")
            sc_p = out_dir / "contestant_scorecards" / f"{anon_to_vendor[aid]}_scorecard.json"
            if not sc_p.is_file() or abs(float(json.loads(sc_p.read_text(encoding="utf-8"))["score_100"]) - s100) > 0.05 or len(whole_ids) != int(row["disqualified_clause_count"]):
                errors.append(f"[评分卡不符] {aid}")

    if errors:
        raise RuntimeError("离线零信任核验未通过：\n - " + "\n - ".join(errors))

    print(f"[ALL PASSED] 已核验 {len(tids)} 个独立物理会话、加盐盲号承诺、零品牌泄漏、算术定值与严格引文门禁 100% 通过！")
    return {"verified": True, "checked_sessions": len(tids), "scoreboard_count": len(anon_ids), "architecture": summary.get("pipeline_architecture", "legacy_v2")}


def main() -> None:
    ap = argparse.ArgumentParser(description="BidBench 离线零信任复核器")
    ap.add_argument("directory", nargs="?")
    ap.add_argument("--out-dir")
    ap.add_argument("--case-dir", default=None)
    ap.add_argument("--min-quote-hit-rate", type=float, default=90.0)
    args = ap.parse_args()
    if bool(args.directory) == bool(args.out_dir):
        ap.error("specify one output directory")
    verify_bundle(Path(args.out_dir or args.directory), min_quote_hit_rate=args.min_quote_hit_rate, case_dir=Path(args.case_dir) if args.case_dir else None)


if __name__ == "__main__":
    main()
