#!/usr/bin/env python3
"""BidBench v2 评标证据包零信任离线硬核验器（verify_run_bundle.py · 蓝军加固版）。

硬性门禁（任一不通过立即以非零状态码退出，绝不静默跳过）：
1. 材料完备性门禁：prepared_materials/submissions 必须存在且覆盖全部参评盲号（杜绝漏打包静默空跑）；
2. 全链路零品牌泄漏：扫描全部脱敏文本（submission_pages.md / submission_structured.md）、全部会话输出（stage_outputs/*.json）、
   匿名公证报告（final_anonymous_report.md）及 JSONL 通信日志，零品牌词、零前置免责声明残留、零 ANON-XX 焊死页眉；
3. 加盐密码学承诺核验：核对 private_blind_key.json 中的 256-bit 随机盐 + mapping 计算出的 SHA-256 与 final_summary.json 完全一致；
4. 真实物理会话唯一性：逐行扫描 logs/*.events.jsonl 提取真实 thread.started / session_id（严禁回退文件名恒真放行），校验会话数与阶段完备；
5. 加权/直加算分公式与 1:1 评分项双射闭合：逐项重算技术总分与折算得分率，误差 <= 1e-4；
6. 严格引文真实性硬门禁：按严格省略号全片段命中规则回查计分引文、复核引文与否决引文（触发否决的证据引文要求 100% 命中，总引文命中率 >= 90%）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scoring.agent_judge.doc_prep import DISCLAIMER_HEADER_RE, assert_pdf_cjk_render_integrity, load_brand_redactor  # noqa: E402
from scoring.doc_parser import compute_tender_bundle_sha256, is_git_lfs_pointer, sha256_file  # noqa: E402
from scoring.agent_judge.orchestrator import (  # noqa: E402
    assign_standard_ranks_with_disputes,
    collect_disputed_item_ids_for_pair,
    compute_disqualification_outcome,
    compute_item_weighted_total,
    compute_pair_swing_amplitude_100,
    compute_symmetric_match_denominator,
    find_unverifiable_whole_dq_ids,
    is_no_quote_placeholder,
    normalize_for_quote_match,
    round_score_100,
    validate_evaluation_bijection,
    validate_rubric_arithmetic,
    verify_quote_in_corpus,
)


SAFE_VENDOR_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _esc_md_cell(s: Any) -> str:
    return str(s or "").replace("|", "\\|").replace("\n", "<br/>")


def extract_real_thread_id(log_path: Path) -> str | None:
    for line in log_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            evt = json.loads(s)
        except json.JSONDecodeError:
            continue
        tid = evt.get("thread_id") or evt.get("session_id")
        if isinstance(tid, str) and len(tid) >= 8:
            return tid
    return None


def verify_bundle(
    out_dir: Path,
    min_quote_hit_rate: float = 90.0,
    *,
    case_dir: Path | None = None,
) -> None:
    summary_path = out_dir / "final_summary.json"
    if not summary_path.exists():
        raise FileNotFoundError(f"缺少 final_summary.json: {summary_path}")

    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    if case_dir is not None:
        cfg_p_early = case_dir / "case-config.json"
        if not cfg_p_early.is_file():
            raise FileNotFoundError(f"目标场次缺少 case-config.json: {cfg_p_early}")
        cfg_early = json.loads(cfg_p_early.read_text(encoding="utf-8"))
        exp_cid = str(cfg_early.get("case_id") or "")
        got_cid = str(summary.get("case_id") or "")
        if exp_cid and got_cid != exp_cid:
            print(
                f"\n[FAILED] [跨场重放掉包拦截] 证据包 case_id={got_cid!r} != 目标场次 case-config.json case_id={exp_cid!r}！"
            )
            sys.exit(1)

    if summary.get("schema") == "bidbench.agent_judge.v2.halted":
        print(f"[HALTED CASE VERIFIED] 材料不足以计算总分，已按第五.2条熔断: {summary.get('reason')}")
        return

    brand_pats, _, _ = load_brand_redactor(REPO_ROOT / "scoring" / "brand_redaction.json")
    errors: list[str] = []

    # 0. 若包含起跑公证锚点 start-anchor.json，交叉核对 case_id、招标包指纹与 SKILL.md 指纹闭环
    start_anchor_p = out_dir / "start-anchor.json"
    if start_anchor_p.is_file():
        sa = json.loads(start_anchor_p.read_text(encoding="utf-8"))
        if summary.get("case_id") and sa.get("case_id") and str(sa["case_id"]) != str(summary["case_id"]):
            errors.append(f"[起跑锚点不符] start-anchor case_id={sa.get('case_id')} != summary={summary.get('case_id')}")
        if summary.get("tender_sha256") and sa.get("tender_bundle_sha256") and sa["tender_bundle_sha256"] != summary["tender_sha256"]:
            errors.append(
                f"[起跑招标指纹不符] start-anchor tender_bundle_sha256={sa.get('tender_bundle_sha256')} != summary={summary.get('tender_sha256')}"
            )
        if summary.get("skill_sha256") and sa.get("skill_sha256") and sa["skill_sha256"] != summary["skill_sha256"]:
            errors.append(
                f"[起跑指令指纹不符] start-anchor skill_sha256={sa.get('skill_sha256')} != summary={summary.get('skill_sha256')}"
            )

    stage_dir = out_dir / "stage_outputs"
    locked_rubric_path = stage_dir / "stage1_locked_rubric.json"
    if not locked_rubric_path.exists():
        errors.append("[缺失锁定评分表] 缺少 stage_outputs/stage1_locked_rubric.json")
        locked_rubric: dict[str, Any] = {}
    else:
        locked_rubric = json.loads(locked_rubric_path.read_text(encoding="utf-8"))
        errors.extend(f"[评分表算术失衡] {msg}" for msg in validate_rubric_arithmetic(locked_rubric))

    # 0B. 若绑定目标 case_dir，强制交叉核对招标原件聚合哈希、赛前锁定评分表哈希与 submissions-lock.json 全员参评原件 SHA-256（彻底封堵跨场 Release 重放掉包）
    lock_by_vid: dict[str, dict[str, Any]] = {}
    if case_dir is not None:
        inp_dir_c = case_dir / "input"
        if inp_dir_c.is_dir():
            try:
                actual_t_sha, _ = compute_tender_bundle_sha256(inp_dir_c)
                if summary.get("tender_sha256") and summary["tender_sha256"] != actual_t_sha:
                    errors.append(
                        f"[跨场招标包掉包拦截] 证据包 tender_sha256={summary.get('tender_sha256')} != 目标场次 input/ ({actual_t_sha})"
                    )
            except Exception as exc_t:
                errors.append(f"[招标包哈希核验异常] {exc_t}")

        case_rub_p = case_dir / "locked_rubric_v2.json"
        if case_rub_p.is_file():
            case_rub_sha = sha256_file(case_rub_p)
            if summary.get("locked_rubric_sha256") and summary["locked_rubric_sha256"] != case_rub_sha:
                errors.append(
                    f"[跨场评分表掉包拦截] 证据包 locked_rubric_sha256={summary.get('locked_rubric_sha256')} != 目标场次 locked_rubric_v2.json ({case_rub_sha})"
                )
            if locked_rubric_path.is_file() and sha256_file(locked_rubric_path) != case_rub_sha:
                errors.append(
                    f"[评分表文件不一致] stage1_locked_rubric.json ({sha256_file(locked_rubric_path)}) != 目标场次 locked_rubric_v2.json ({case_rub_sha})"
                )

        sub_lock_p = case_dir / "submissions-lock.json"
        if sub_lock_p.is_file():
            sl_doc = json.loads(sub_lock_p.read_text(encoding="utf-8"))
            if sl_doc.get("case_id") and str(sl_doc["case_id"]) != str(summary.get("case_id") or ""):
                errors.append(
                    f"[交卷锁场次不符] submissions-lock case_id={sl_doc.get('case_id')} != summary={summary.get('case_id')}"
                )
            for ent_sl in sl_doc.get("entries") or []:
                vid_sl = str(ent_sl.get("id") or ent_sl.get("vendor_id") or "").strip()
                if vid_sl:
                    lock_by_vid[vid_sl] = ent_sl

    # 1. 核验加盐盲号承诺哈希 + 与 scoreboard 的 1:1 身份映射防调包
    blind_key_path = out_dir / "private_blind_key.json"
    bk_by_aid: dict[str, dict[str, Any]] = {}
    if not blind_key_path.exists():
        errors.append("[缺失盲号密钥文件] 缺少 private_blind_key.json")
    else:
        bk = json.loads(blind_key_path.read_text(encoding="utf-8"))
        salt_hex = bk.get("salt_hex", "")
        if len(salt_hex) < 32:
            errors.append("[盲号承诺缺少随机盐] salt_hex 长度不足 128-bit，无法防御 5!=120 排列枚举破解")
        recalc_commit = hashlib.sha256(
            json.dumps({"salt_hex": salt_hex, "mapping": bk.get("mapping")}, ensure_ascii=False, sort_keys=True).encode(
                "utf-8"
            )
        ).hexdigest()
        if recalc_commit != summary.get("blind_key_commitment_sha256"):
            errors.append(
                f"[盲号承诺篡改] 重算哈希 {recalc_commit} != summary 记录 {summary.get('blind_key_commitment_sha256')}"
            )
        for ent in bk.get("mapping", []):
            bk_by_aid[str(ent.get("anon_id"))] = ent

    # 2. 硬校验 prepared_materials 存在、零品牌词泄漏、零前置免责声明泄漏、零 ANON 页眉焊死
    prep_subs = out_dir / "prepared_materials" / "submissions"
    scoreboard = summary.get("scoreboard", [])
    if len(scoreboard) < 1:
        errors.append("[空跑拦截] scoreboard 参评标书数量为 0，禁止空场次入库")
    if bk_by_aid:
        sb_aids = [str(r.get("anon_id")) for r in scoreboard]
        if set(sb_aids) != set(bk_by_aid.keys()) or len(sb_aids) != len(bk_by_aid):
            errors.append(f"[盲号映射集合失配] scoreboard {sorted(sb_aids)} != private_blind_key {sorted(bk_by_aid.keys())}")
        else:
            for r in scoreboard:
                aid_k = str(r.get("anon_id"))
                bk_ent = bk_by_aid[aid_k]
                if r.get("vendor_id") != bk_ent.get("vendor_id") or r.get("display_name") != bk_ent.get("display_name"):
                    errors.append(
                        f"[身份调包拦截] {aid_k} 在 final_summary.json 中为 ({r.get('vendor_id')}, {r.get('display_name')})，"
                        f"与加盐盲底 ({bk_ent.get('vendor_id')}, {bk_ent.get('display_name')}) 不符！"
                    )
    tender_parts = [json.dumps(locked_rubric, ensure_ascii=False)]
    for t_name in ("tender_full.md", "tender_pages.md"):
        t_p = out_dir / "prepared_materials" / "tender" / t_name
        if t_p.exists():
            tender_parts.append(t_p.read_text(encoding="utf-8", errors="ignore"))
    tender_allow_blob = "\n".join(tender_parts).lower()

    if not prep_subs.exists():
        errors.append("[证据包残缺] 缺少 prepared_materials/submissions 目录，禁止跳过脱敏与引文核验")
    else:
        anon_stamp_re = re.compile(r"===\s*\[ANON-\d+", re.I)
        for row in scoreboard:
            aid = row["anon_id"]
            sub_d = prep_subs / aid
            if not sub_d.exists():
                errors.append(f"[证据包残缺] 缺少 {aid} 预处理目录")
                continue
            for md_name in ("submission_pages.md", "submission_structured.md"):
                p = sub_d / md_name
                if not p.exists():
                    errors.append(f"[缺失文本] 缺少 {aid}/{md_name}")
                    continue
                txt = p.read_text(encoding="utf-8")
                for bp in brand_pats:
                    m = bp.search(txt)
                    if m and m.group(0).lower() not in tender_allow_blob:
                        errors.append(f"[品牌泄漏] {aid}/{md_name} 残留品牌词: {m.group(0)}")
                for ln in txt[:1800].splitlines():
                    if DISCLAIMER_HEADER_RE.match(ln.strip()):
                        errors.append(f"[免责页漏脱敏] {aid}/{md_name} 前 1800 字残留平台免责声明标题: {ln.strip()}")
                        break
                if anon_stamp_re.search(txt[:500]):
                    errors.append(f"[盲号焊死] {aid}/{md_name} 页眉含固定 ANON 编号，破坏下游重盲隔离")
            if (sub_d / "submission_structured.md").exists() and (sub_d / "submission_pages.md").exists():
                try:
                    assert_pdf_cjk_render_integrity(
                        (sub_d / "submission_structured.md").read_text(encoding="utf-8"),
                        (sub_d / "submission_pages.md").read_text(encoding="utf-8"),
                        label=aid,
                    )
                except Exception as exc:
                    errors.append(str(exc))

    # 全量扫描匿名公证报告、全部阶段会话输出 (stage_outputs/*.json) 及全部 JSONL 通信日志，防图片水印被模型读出写进评语或思考链泄盲
    anon_rep = out_dir / "final_anonymous_report.md"
    if not anon_rep.exists():
        errors.append("[缺失匿名报告] 缺少 final_anonymous_report.md")
    else:
        rep_txt = anon_rep.read_text(encoding="utf-8")
        for bp in brand_pats:
            m = bp.search(rep_txt)
            if m and m.group(0).lower() not in tender_allow_blob:
                errors.append(f"[报告泄盲] final_anonymous_report.md 出现品牌词: {m.group(0)}")

    unblind_rep_p = out_dir / "final_unblinded_calibration_report.md"
    if not unblind_rep_p.exists():
        errors.append("[缺失揭盲校准报告] 缺少 final_unblinded_calibration_report.md")

    if stage_dir.exists():
        for sj in sorted(stage_dir.glob("*.json")):
            if sj.name.startswith("stage1_"):
                continue
            st_txt = sj.read_text(encoding="utf-8", errors="ignore")
            for bp in brand_pats:
                m = bp.search(st_txt)
                if m and m.group(0).lower() not in tender_allow_blob:
                    errors.append(f"[会话输出泄盲] stage_outputs/{sj.name} 出现品牌词: {m.group(0)}")
                    break

    # 决策 A1：原始 JSONL 禁止事后篡改；全量无 break 扫描所有非招标品牌命中词，并校验每条告警在两份 Markdown 报告 3.3 节已公开披露
    disclosed_vision_logs: dict[str, set[str]] = {}
    vision_alerts_list = summary.get("vision_brand_watermark_alerts", [])
    anon_rep_txt = anon_rep.read_text(encoding="utf-8") if anon_rep.exists() else ""
    unblind_rep_txt = unblind_rep_p.read_text(encoding="utf-8") if unblind_rep_p.exists() else ""

    for va in vision_alerts_list:
        lf_k = str(va.get("log_file") or "")
        terms_list = [str(t) for t in va.get("matched_terms", []) if str(t).strip()]
        disclosed_vision_logs.setdefault(lf_k, set()).update(t.lower() for t in terms_list)
        if anon_rep_txt and (f"`{lf_k}`" not in anon_rep_txt or "原图像素水印显式披露告警" not in anon_rep_txt):
            errors.append(f"[水印告警隐瞒] final_anonymous_report.md 未公开披露日志告警: {lf_k}")
        if unblind_rep_txt:
            if f"`{lf_k}`" not in unblind_rep_txt or "原图像素水印显式披露告警" not in unblind_rep_txt:
                errors.append(f"[水印告警隐瞒] final_unblinded_calibration_report.md 未公开披露日志告警: {lf_k}")
            for t_str in terms_list:
                if t_str not in unblind_rep_txt:
                    errors.append(f"[水印词未如实披露] final_unblinded_calibration_report.md 未列出告警命中词 {t_str} ({lf_k})")

    base64_uri_re = re.compile(r"data:image/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=]+")
    logs_dir = out_dir / "logs"
    log_files = sorted(logs_dir.glob("*.events.jsonl")) if logs_dir.exists() else []
    for lf in log_files:
        if lf.name.startswith("stage1_"):
            continue
        lf_txt = base64_uri_re.sub("data:image/scrubbed", lf.read_text(encoding="utf-8", errors="ignore"))
        seen_hits_in_log: set[str] = set()
        for bp in brand_pats:
            for m in bp.finditer(lf_txt):
                hit_tok = m.group(0)
                hit_low = hit_tok.lower()
                if hit_low in tender_allow_blob or hit_low in seen_hits_in_log:
                    continue
                seen_hits_in_log.add(hit_low)
                if hit_low in disclosed_vision_logs.get(lf.name, set()):
                    print(f"  [VISION WATERMARK ALERT DISCLOSED] logs/{lf.name} 命中已公开披露的原图水印词: {hit_tok}")
                else:
                    errors.append(f"[JSONL日志未披露泄盲] logs/{lf.name} 出现未在告警台账公开披露的品牌词: {hit_tok}")
    min_expected_sessions = 1 + 2 * len(scoreboard)  # 至少含 Stage1 + Stage2(N) + Stage3B(N)
    if len(log_files) < min_expected_sessions:
        errors.append(
            f"[会话日志数量不足] 仅找到 {len(log_files)} 个 .events.jsonl（至少应有 {min_expected_sessions} 个独立会话）"
        )
    seen_tids: dict[str, str] = {}
    for lf in log_files:
        tid = extract_real_thread_id(lf)
        if not tid:
            errors.append(f"[无效会话日志] {lf.name} 未提取到真实的 Codex thread_id/session_id")
            continue
        if tid in seen_tids:
            errors.append(f"[会话复用违规] {lf.name} 与 {seen_tids[tid]} 共用了同一会话 ID {tid}")
        else:
            seen_tids[tid] = lf.name

    # 4. 逐份核对评分项/否决项/核查清单 1:1 双射、加权/直加算分公式、否决结果对账、名次排序、scorecard.json 严格双射与严格引文硬门禁
    recalc_score_100_by_aid: dict[str, float] = {}
    r_fin_by_aid: dict[str, dict[str, Any]] = {}
    sc_dir = out_dir / "contestant_scorecards"
    if not sc_dir.is_dir():
        errors.append("[缺失厂商评分卡目录] 缺少 contestant_scorecards 目录，禁止跳过评分卡真源核验")
    else:
        expected_sc_names: set[str] = set()
        for r_sb in scoreboard:
            v_sb = str(r_sb.get("vendor_id") or "").strip()
            if not SAFE_VENDOR_ID_RE.match(v_sb):
                errors.append(f"[非法厂商ID] scoreboard 存在非法 vendor_id: {v_sb!r}")
            else:
                expected_sc_names.add(f"{v_sb}_scorecard.json")
        for fe_sb in summary.get("failed_contestants", []):
            fv_sb = str(fe_sb.get("vendor_id") or "").strip()
            if not SAFE_VENDOR_ID_RE.match(fv_sb):
                errors.append(f"[非法厂商ID] failed_contestants 存在非法 vendor_id: {fv_sb!r}")
            else:
                expected_sc_names.add(f"{fv_sb}_scorecard.json")
        actual_sc_names = {p.name for p in sc_dir.glob("*_scorecard.json")}
        if actual_sc_names != expected_sc_names:
            errors.append(
                f"[评分卡文件集失配] contestant_scorecards 实际文件 {sorted(actual_sc_names)} != 预期 {sorted(expected_sc_names)}"
            )

    s3a_ck_path = stage_dir / "stage3a_neutral_checklist.json"
    expected_ck_ids: list[str] | None = None
    if s3a_ck_path.is_file():
        ck_data = json.loads(s3a_ck_path.read_text(encoding="utf-8"))
        expected_ck_ids = [str(c.get("check_id") or "") for c in ck_data.get("checklist_items", [])]
        if len(expected_ck_ids) != len(set(expected_ck_ids)) or any(not x for x in expected_ck_ids):
            errors.append("[核查清单ID异常] stage3a_neutral_checklist.json 存在空或重复的 check_id")

    preloaded_fin_evals: dict[str, list[dict[str, Any]]] = {}
    for row_pre in scoreboard:
        aid_pre = row_pre["anon_id"]
        fp_pre = stage_dir / f"stage3_final_{aid_pre}.json"
        if fp_pre.is_file():
            try:
                preloaded_fin_evals[aid_pre] = json.loads(fp_pre.read_text(encoding="utf-8")).get("final_item_evaluations", [])
            except Exception:
                pass
    common_denom_v = (
        compute_symmetric_match_denominator(preloaded_fin_evals, locked_rubric)
        if locked_rubric
        else 0.0
    )

    for row in scoreboard:
        aid = row["anon_id"]
        fin_p = stage_dir / f"stage3_final_{aid}.json"
        if not fin_p.exists():
            errors.append(f"[缺失定分文件] 缺少 {fin_p.name}")
            continue
        r_fin = json.loads(fin_p.read_text(encoding="utf-8"))
        r_fin_by_aid[aid] = r_fin
        try:
            validate_evaluation_bijection(r_fin, locked_rubric, f"Verify-{aid}")
        except Exception as exc:
            errors.append(str(exc))
            continue
        if expected_ck_ids is not None:
            got_ar_ids = [str(a.get("check_id") or "") for a in r_fin.get("audit_results", [])]
            if len(got_ar_ids) != len(set(got_ar_ids)) or set(got_ar_ids) != set(expected_ck_ids):
                errors.append(
                    f"[核查清单双射失配] {aid}: stage3_final audit_results {sorted(got_ar_ids)} != stage3a {sorted(expected_ck_ids)}"
                )

        calc_earned, _ = compute_item_weighted_total(r_fin["final_item_evaluations"], locked_rubric)
        if abs(calc_earned - float(row["technical_score"])) > 1e-4:
            errors.append(f"[算分不一致] {aid}: 重算技术总分 {calc_earned} != 成绩表 {row['technical_score']}")

        denom = common_denom_v if common_denom_v > 0 else float(locked_rubric["scorable_technical_max_score"])
        raw_pct = (calc_earned / denom * 100.0) if denom > 0 else 0.0
        calc_rate = round(raw_pct, 2)
        calc_100 = round_score_100(raw_pct)
        recalc_score_100_by_aid[aid] = calc_100
        if abs(calc_rate - float(row["score_rate_pct"])) > 1e-2:
            errors.append(f"[折算得分率不一致] {aid}: 重算 {calc_rate}% != 成绩表 {row['score_rate_pct']}%")
        if "score_100" in row and abs(calc_100 - float(row["score_100"])) > 1e-2:
            errors.append(f"[100分制展示得分不一致] {aid}: 重算 {calc_100} != 成绩表 {row['score_100']}")

        # 独立从 stage3_final_{aid}.json 重算否决结论并与 final_summary.json 严格对账（杜绝事后删空 triggered_disqualifications 或把无法核验项静默算过审）
        calc_trig_dqs, calc_whole_ids = compute_disqualification_outcome(
            r_fin.get("final_disqualification_checks", []), locked_rubric
        )
        calc_unverif_whole_ids = find_unverifiable_whole_dq_ids(
            r_fin.get("final_disqualification_checks", []), locked_rubric
        )
        calc_trig_ids = [d["rule_id"] for d in calc_trig_dqs]
        rep_trig_ids = [d["rule_id"] for d in row.get("triggered_disqualifications", [])]
        if sorted(calc_trig_ids) != sorted(rep_trig_ids):
            errors.append(f"[否决清单篡改] {aid}: stage3_final 触发 {calc_trig_ids} != final_summary {rep_trig_ids}")
        calc_sub_pass = (len(calc_whole_ids) == 0) and (len(calc_unverif_whole_ids) == 0)
        if "substantive_pass" in row and bool(row["substantive_pass"]) != calc_sub_pass:
            errors.append(f"[合规过审状态不一致] {aid}: 重算 {calc_sub_pass} != final_summary {row['substantive_pass']}")
        if "disqualified_clause_count" in row and int(row["disqualified_clause_count"]) != len(calc_whole_ids):
            errors.append(
                f"[触发废标项计数不一致] {aid}: 重算 {len(calc_whole_ids)} != final_summary {row['disqualified_clause_count']}"
            )
        if "unverifiable_disqualification_count" in row and int(row["unverifiable_disqualification_count"]) != len(calc_unverif_whole_ids):
            errors.append(
                f"[无法核验否决项计数不一致] {aid}: 重算 {len(calc_unverif_whole_ids)} != final_summary {row['unverifiable_disqualification_count']}"
            )

        # 核对单厂商 scorecard.json（排行榜唯一真源）与 final_summary.json 100% 吻合
        vid = str(row.get("vendor_id") or "").strip()
        if sc_dir.is_dir() and vid:
            sc_p = sc_dir / f"{vid}_scorecard.json"
            if not sc_p.exists():
                errors.append(f"[缺失厂商评分卡] 缺少 contestant_scorecards/{vid}_scorecard.json")
            else:
                sc_obj = json.loads(sc_p.read_text(encoding="utf-8"))
                if sc_obj.get("vendor_id") != vid:
                    errors.append(f"[评分卡厂商ID篡改] {vid}_scorecard.json vendor_id={sc_obj.get('vendor_id')} != {vid}")
                if "case_id" in sc_obj and summary.get("case_id") and sc_obj.get("case_id") != summary.get("case_id"):
                    errors.append(f"[评分卡题号篡改] {vid}_scorecard.json case_id={sc_obj.get('case_id')} != {summary.get('case_id')}")
                if "run_tag" in sc_obj and sc_obj.get("run_tag") != "official":
                    errors.append(f"[评分卡标签异常] {vid}_scorecard.json run_tag={sc_obj.get('run_tag')} != 'official'")
                if abs(float(sc_obj.get("final_total", -1)) - calc_100) > 1e-2:
                    errors.append(f"[评分卡篡改] {vid}_scorecard.json final_total={sc_obj.get('final_total')} != 重算 {calc_100}")
                for opt_k in ("score_100", "raw_total"):
                    if opt_k in sc_obj and abs(float(sc_obj[opt_k]) - calc_100) > 1e-2:
                        errors.append(f"[评分卡字段篡改] {vid}_scorecard.json {opt_k}={sc_obj[opt_k]} != 重算 {calc_100}")
                if "technical_score" in sc_obj and abs(float(sc_obj["technical_score"]) - calc_earned) > 1e-4:
                    errors.append(
                        f"[评分卡原表分篡改] {vid}_scorecard.json technical_score={sc_obj['technical_score']} != 重算 {calc_earned}"
                    )
                if sc_obj.get("rank") != row.get("rank"):
                    errors.append(f"[评分卡名次篡改] {vid}_scorecard.json rank={sc_obj.get('rank')} != summary {row.get('rank')}")
                if bool(sc_obj.get("substantive_pass", True)) != calc_sub_pass:
                    errors.append(
                        f"[评分卡合规状态篡改] {vid}_scorecard.json substantive_pass={sc_obj.get('substantive_pass')} != 重算 {calc_sub_pass}"
                    )
                if sc_obj.get("anon_id") != aid:
                    errors.append(f"[评分卡盲号不符] {vid}_scorecard.json anon_id={sc_obj.get('anon_id')} != {aid}")

        sub_d = prep_subs / aid
        if sub_d.exists() and (sub_d / "submission_pages.md").exists():
            corpus = (sub_d / "submission_pages.md").read_text(encoding="utf-8") + "\n" + (
                sub_d / "submission_structured.md"
            ).read_text(encoding="utf-8")
            corpus_norm = normalize_for_quote_match(corpus)
            checked, hit = 0, 0
            for it in r_fin["final_item_evaluations"]:
                for eq in it["evidence_quotes"]:
                    q = (eq.get("verbatim_quote") or "").strip()
                    if not is_no_quote_placeholder(q):
                        checked += 1
                        if verify_quote_in_corpus(q, corpus_norm):
                            hit += 1
            for ar in r_fin["audit_results"]:
                if ar.get("applicable"):
                    q = (ar.get("verbatim_quote") or "").strip()
                    if not is_no_quote_placeholder(q):
                        checked += 1
                        if verify_quote_in_corpus(q, corpus_norm):
                            hit += 1
            for dq in calc_trig_dqs:
                q = (dq.get("evidence_quote") or "").strip()
                if not is_no_quote_placeholder(q):
                    checked += 1
                    if verify_quote_in_corpus(q, corpus_norm):
                        hit += 1
                    else:
                        errors.append(f"[否决引文失真] {aid} 触发否决条款 {dq['rule_id']} 的引文未在原文精确命中: {q[:60]}")

            rate = (hit / checked * 100.0) if checked > 0 else 100.0
            if checked == 0 and calc_earned > 0:
                errors.append(f"[零引文违规] {aid} 取得了正分 ({calc_earned}) 但未提供任何可核验标书原文引文")
            elif checked > 0 and rate < min_quote_hit_rate:
                errors.append(f"[引文命中率低于门禁] {aid} 引文精确命中率 {rate:.1f}% ({hit}/{checked}) < {min_quote_hit_rate}%")
            print(f"  [OK] {aid} ({row['display_name']}): 100分制得分={calc_100:.1f} (原表={calc_earned}) | 严格引文命中={hit}/{checked} ({rate:.1f}%)")

    # 5. 从锁定评分表独立重算争议阈值、核验 Stage 4 争议复核物理会话与算分，重算全员标准竞赛名次并逐行绑定核对两份 Markdown 成绩表
    if len(recalc_score_100_by_aid) == len(scoreboard) and scoreboard and locked_rubric:
        tech_max_rub = float(locked_rubric.get("scorable_technical_max_score") or 0.0)
        min_step_rub = float(locked_rubric.get("min_nonzero_tier_step") or 0.5)
        expected_disp_th = max(2.0, round((min_step_rub / tech_max_rub * 100.0) if tech_max_rub > 0 else 2.0, 2))
        if "dispute_threshold" in summary and abs(float(summary["dispute_threshold"]) - expected_disp_th) > 1e-2:
            errors.append(
                f"[争议阈值篡改] summary dispute_threshold={summary.get('dispute_threshold')} != 锁定评分表重算 {expected_disp_th}"
            )

        distinct_sc = sorted(set(recalc_score_100_by_aid.values()), reverse=True)
        clusters_v = [
            (sc, sorted(a for a, v in recalc_score_100_by_aid.items() if abs(v - sc) < 1e-6))
            for sc in distinct_sc
        ]
        peer_iids = {it["item_id"] for it in locked_rubric.get("included_items", []) if it.get("requires_peer_comparison")}
        non_peer_iids = [it["item_id"] for it in locked_rubric.get("included_items", []) if it["item_id"] not in peer_iids]

        s2_by_aid: dict[str, dict[str, Any]] = {}
        for aid_k in recalc_score_100_by_aid:
            s2_p = stage_dir / f"stage2_initial_{aid_k}.json"
            if s2_p.is_file():
                s2_by_aid[aid_k] = json.loads(s2_p.read_text(encoding="utf-8"))

        required_disputes: dict[tuple[tuple[str, ...], tuple[str, ...]], tuple[int, list[str], list[str], list[str]]] = {}
        for c_idx in range(len(clusters_v) - 1):
            hi_sc, hi_m = clusters_v[c_idx]
            lo_sc, lo_m = clusters_v[c_idx + 1]
            gap_v = round(hi_sc - lo_sc, 2)
            swing_v = compute_pair_swing_amplitude_100(
                hi_m, lo_m, s2_by_aid, r_fin_by_aid, locked_rubric, common_denom=common_denom_v
            )
            if gap_v > 0 and (gap_v <= expected_disp_th or swing_v >= gap_v) and all(a in r_fin_by_aid for a in hi_m + lo_m):
                diff_iids = collect_disputed_item_ids_for_pair(hi_m + lo_m, non_peer_iids, s2_by_aid, r_fin_by_aid)
                if diff_iids:
                    required_disputes[(tuple(hi_m), tuple(lo_m))] = (c_idx, hi_m, lo_m, diff_iids)

        reported_disputes = summary.get("dispute_rechecks", [])
        rep_dp_by_key: dict[tuple[tuple[str, ...], tuple[str, ...]], dict[str, Any]] = {}
        for dp in reported_disputes:
            uk = tuple(sorted(str(x) for x in dp.get("upper_cluster", [])))
            lk = tuple(sorted(str(x) for x in dp.get("lower_cluster", [])))
            if (uk, lk) in rep_dp_by_key:
                errors.append(f"[重复争议复核记录] dispute_rechecks 重复出现簇对 {(uk, lk)}")
            rep_dp_by_key[(uk, lk)] = dp

        if set(rep_dp_by_key.keys()) != set(required_disputes.keys()):
            errors.append(
                f"[争议复核台账伪造或漏审] summary dispute_rechecks 簇对 {sorted(rep_dp_by_key.keys())} != 应触发簇对 {sorted(required_disputes.keys())}"
            )
        else:
            verified_disputes: list[dict[str, Any]] = []
            for pair_k, (c_idx, hi_m, lo_m, diff_iids) in required_disputes.items():
                pair_tag = f"C{c_idx+1}_vs_C{c_idx+2}"
                dp_summary_p = stage_dir / f"stage4_dispute_{pair_tag}.json"
                if not dp_summary_p.is_file():
                    errors.append(f"[缺失争议复核汇总] 缺少 stage_outputs/{dp_summary_p.name}")
                    continue
                rechk_100: dict[str, float] = {}
                diff_set = set(diff_iids)
                all_dp_sessions_ok = True
                for idx_r, orig_aid in enumerate(hi_m + lo_m, start=1):
                    fresh_code = f"DISPUTE-{c_idx+1:02d}-{idx_r:02d}"
                    r_json_p = stage_dir / f"stage4_rechk_{pair_tag}_{fresh_code}.json"
                    r_log_p = logs_dir / f"stage4_rechk_{pair_tag}_{fresh_code}.events.jsonl"
                    if not r_json_p.is_file() or not r_log_p.is_file():
                        errors.append(f"[缺失争议复核物理会话] 缺少 {r_json_p.name} 或 logs/{r_log_p.name}")
                        all_dp_sessions_ok = False
                        continue
                    dp_ev_obj = json.loads(r_json_p.read_text(encoding="utf-8"))
                    dp_evs = dp_ev_obj.get("item_evaluations", [])
                    got_dp_ids = [x.get("item_id") for x in dp_evs]
                    if set(got_dp_ids) != diff_set or len(got_dp_ids) != len(diff_set):
                        errors.append(f"[争议复核项不符] {r_json_p.name} 输出项 {got_dp_ids} != {diff_iids}")
                        all_dp_sessions_ok = False
                        continue
                    orig_sub_d = prep_subs / orig_aid
                    if orig_sub_d.is_dir() and (orig_sub_d / "submission_pages.md").is_file():
                        dp_corp = normalize_for_quote_match(
                            (orig_sub_d / "submission_pages.md").read_text(encoding="utf-8")
                            + "\n"
                            + (orig_sub_d / "submission_structured.md").read_text(encoding="utf-8")
                        )
                        d_qc, d_qh = 0, 0
                        for x_dp in dp_evs:
                            for eq_dp in x_dp.get("evidence_quotes", []):
                                qs_dp = (eq_dp.get("verbatim_quote") or "").strip()
                                if not is_no_quote_placeholder(qs_dp):
                                    d_qc += 1
                                    if verify_quote_in_corpus(qs_dp, dp_corp):
                                        d_qh += 1
                        if d_qc > 0 and (d_qh / d_qc * 100.0) < min_quote_hit_rate:
                            errors.append(f"[争议复核引文失真] {r_json_p.name} 命中率 ({d_qh}/{d_qc}) < {min_quote_hit_rate}%")
                    dp_map = {x["item_id"]: x for x in dp_evs}
                    merged_evs = [dp_map.get(ox["item_id"], ox) for ox in r_fin_by_aid[orig_aid]["final_item_evaluations"]]
                    t_earn_r, _ = compute_item_weighted_total(merged_evs, locked_rubric)
                    d_r = common_denom_v if common_denom_v > 0 else tech_max_rub
                    rechk_100[orig_aid] = round_score_100((t_earn_r / d_r * 100.0) if d_r > 0 else 0.0)
                if all_dp_sessions_ok:
                    exp_stable = min(rechk_100[a] for a in hi_m) > max(rechk_100[a] for a in lo_m)
                    rep_dp = rep_dp_by_key[pair_k]
                    if bool(rep_dp.get("order_stable")) != exp_stable:
                        errors.append(
                            f"[争议复核结论篡改] {pair_tag} 重算 order_stable={exp_stable} ({rechk_100}) != summary {rep_dp.get('order_stable')}"
                        )
                    verified_disputes.append(rep_dp)

        calc_ranks, _ = assign_standard_ranks_with_disputes(
            recalc_score_100_by_aid,
            reported_disputes,
            expected_disp_th,
        )
        for row in scoreboard:
            aid = row["anon_id"]
            rk = calc_ranks[aid]
            calc_100 = recalc_score_100_by_aid[aid]
            if int(row.get("rank", -1)) != rk:
                errors.append(f"[名次篡改] {aid}: 重算标准竞赛名次={rk} != final_summary={row.get('rank')}")

            # 单行正则严格绑定 | 名次 | 参评编号/产品名 | 得分 |，彻底封堵“甲乙跨行换分不报警”漏洞
            sc_str = f"{calc_100:.1f}"
            if anon_rep_txt:
                anon_row_pat = re.compile(
                    rf"^\|\s*\*\*[^|\n]*第\s*{rk}\s*名[^|\n]*\*\*\s*\|\s*\*\*{re.escape(aid)}\*\*\s*\|\s*\*\*{re.escape(sc_str)}\*\*\s*\|",
                    re.M,
                )
                if not anon_row_pat.search(anon_rep_txt):
                    errors.append(
                        f"[匿名报告成绩表行失配] final_anonymous_report.md 未找到精确绑定行 (第 {rk} 名 | {aid} | {sc_str})"
                    )
            if unblind_rep_txt and row.get("display_name"):
                esc_dn = _esc_md_cell(row["display_name"])
                unblind_row_pat = re.compile(
                    rf"^\|\s*\*\*[^|\n]*第\s*{rk}\s*名[^|\n]*\*\*\s*\|\s*\*\*{re.escape(esc_dn)}\*\*\s*\|\s*\*\*{re.escape(sc_str)}\*\*\s*\|",
                    re.M,
                )
                if not unblind_row_pat.search(unblind_rep_txt):
                    errors.append(
                        f"[揭盲报告成绩表行失配] final_unblinded_calibration_report.md 未找到精确绑定行 (第 {rk} 名 | {esc_dn} | {sc_str})"
                    )

    # 核对未完赛 0.0 分参评方与无分单列参评方（operator_error / refused / access_restricted）评分卡及报告行一致性
    expected_fail_rk = len(scoreboard) + 1
    for fe in summary.get("failed_contestants", []):
        f_vid = str(fe.get("vendor_id") or "").strip()
        f_code = str(fe.get("failed_code") or "").strip()
        f_dname = _esc_md_cell(fe.get("display_name") or f_vid)
        f_st = str(fe.get("generation_status") or "")
        has_f_sc = bool(fe.get("has_formal_score", f_st not in {"operator_error", "refused", "access_restricted"}))
        if has_f_sc:
            if int(fe.get("rank", -1)) != expected_fail_rk:
                errors.append(f"[未完赛名次异常] {f_vid} rank={fe.get('rank')} != 预期 {expected_fail_rk}")
            if sc_dir.is_dir() and f_vid:
                f_sc_p = sc_dir / f"{f_vid}_scorecard.json"
                if not f_sc_p.exists():
                    errors.append(f"[缺失未完赛评分卡] 缺少 contestant_scorecards/{f_vid}_scorecard.json")
                else:
                    f_sc = json.loads(f_sc_p.read_text(encoding="utf-8"))
                    if (
                        f_sc.get("final_total") is None
                        or float(f_sc.get("final_total", -1)) != 0.0
                        or f_sc.get("generation_status") == "completed"
                        or int(f_sc.get("rank", -1)) != expected_fail_rk
                    ):
                        errors.append(
                            f"[未完赛评分卡异常] {f_vid}_scorecard.json 必须为非 completed、名次 {expected_fail_rk} 且记 0.0 分"
                        )
            if anon_rep_txt and f_code:
                f_anon_pat = re.compile(
                    rf"^\|\s*\*\*[^|\n]*第\s*{expected_fail_rk}\s*名[^|\n]*\*\*\s*\|\s*\*\*{re.escape(f_code)}\*\*\s*\|\s*\*\*0\.0\*\*\s*\|",
                    re.M,
                )
                if not f_anon_pat.search(anon_rep_txt):
                    errors.append(f"[匿名报告未完赛行失配] final_anonymous_report.md 未见 ({expected_fail_rk} | {f_code} | 0.0)")
            if unblind_rep_txt and f_dname:
                f_unb_pat = re.compile(
                    rf"^\|\s*\*\*[^|\n]*第\s*{expected_fail_rk}\s*名[^|\n]*\*\*\s*\|\s*\*\*{re.escape(f_dname)}\*\*\s*\|\s*\*\*0\.0\*\*\s*\|",
                    re.M,
                )
                if not f_unb_pat.search(unblind_rep_txt):
                    errors.append(f"[揭盲报告未完赛行失配] final_unblinded_calibration_report.md 未见 ({expected_fail_rk} | {f_dname} | 0.0)")
        else:
            if f_vid == "xique":
                errors.append("[利益冲突免责违规] 主办方控股关联产品 xique 严禁设为无分免责档（未交卷必须记 0.0 分）！")
            if f_st not in {"operator_error", "refused", "access_restricted"}:
                errors.append(f"[非法无分状态] {f_vid} 状态 {f_st!r} 不允许设为无分单列")
            if fe.get("rank") is not None or fe.get("score_100") is not None:
                errors.append(f"[无分条目字段异常] {f_vid} 无分单列条目 rank 与 score_100 必须为 null")
            if sc_dir.is_dir() and f_vid:
                f_sc_p = sc_dir / f"{f_vid}_scorecard.json"
                if not f_sc_p.exists():
                    errors.append(f"[缺失无分单列评分卡] 缺少 contestant_scorecards/{f_vid}_scorecard.json")
                else:
                    f_sc = json.loads(f_sc_p.read_text(encoding="utf-8"))
                    if f_sc.get("final_total") is not None or f_sc.get("rank") is not None or f_sc.get("has_formal_score") is not False:
                        errors.append(f"[无分评分卡异常] {f_vid}_scorecard.json 必须满足 has_formal_score=False 且 final_total/rank 为 null")
            if anon_rep_txt and f_code:
                ns_anon_pat = re.compile(
                    rf"^\|\s*\*\*无分单列\*\*\s*\|\s*\*\*{re.escape(f_code)}\*\*\s*\|",
                    re.M,
                )
                if not ns_anon_pat.search(anon_rep_txt):
                    errors.append(f"[匿名报告无分行失配] final_anonymous_report.md 未见 (无分单列 | {f_code})")
            if unblind_rep_txt and f_dname:
                ns_unb_pat = re.compile(
                    rf"^\|\s*\*\*无分单列\*\*\s*\|\s*\*\*{re.escape(f_dname)}\*\*\s*\|",
                    re.M,
                )
                if not ns_unb_pat.search(unblind_rep_txt):
                    errors.append(f"[揭盲报告无分行失配] final_unblinded_calibration_report.md 未见 (无分单列 | {f_dname})")

    if lock_by_vid:
        got_all_vids = {str(r.get("vendor_id") or "") for r in scoreboard} | {
            str(fe.get("vendor_id") or "") for fe in summary.get("failed_contestants", [])
        }
        if got_all_vids != set(lock_by_vid.keys()):
            errors.append(
                f"[参评名单与交卷锁失配] 证据包厂商集合 {sorted(got_all_vids)} != submissions-lock.json {sorted(lock_by_vid.keys())}"
            )
        for r_chk in scoreboard:
            vid_c = str(r_chk.get("vendor_id") or "")
            aid_c = str(r_chk.get("anon_id") or "")
            sl_e = lock_by_vid.get(vid_c)
            if sl_e is None:
                continue
            if str(sl_e.get("generation_status") or "completed") != "completed":
                errors.append(f"[交卷状态篡改] {vid_c} 在 submissions-lock 中为 {sl_e.get('generation_status')}，却进入完赛 scoreboard")
            exp_sub_sha = str(sl_e.get("sha256") or "").strip()
            bk_sub_sha = str((bk_by_aid.get(aid_c) or {}).get("submission_sha256") or "").strip()
            if exp_sub_sha and bk_sub_sha and bk_sub_sha != exp_sub_sha:
                errors.append(
                    f"[参评文稿掉包拦截] {vid_c} ({aid_c}) 盲底文稿哈希 {bk_sub_sha} != submissions-lock.json {exp_sub_sha}"
                )
            sub_fn_c = str(sl_e.get("submission_file") or "").strip()
            sub_fp_c = (case_dir / "submissions" / sub_fn_c) if (case_dir and sub_fn_c) else None
            if sub_fp_c and sub_fp_c.is_file() and not is_git_lfs_pointer(sub_fp_c) and exp_sub_sha:
                disk_sha = sha256_file(sub_fp_c)
                if disk_sha != exp_sub_sha:
                    errors.append(f"[磁盘参评原件篡改] {sub_fp_c.name} SHA-256={disk_sha} != submissions-lock {exp_sub_sha}")
        for fe_chk in summary.get("failed_contestants", []):
            fvid_c = str(fe_chk.get("vendor_id") or "")
            sl_fe = lock_by_vid.get(fvid_c)
            if sl_fe is not None and str(sl_fe.get("generation_status") or "") != str(fe_chk.get("generation_status") or ""):
                errors.append(
                    f"[未交卷归因篡改] {fvid_c} 证据包状态 {fe_chk.get('generation_status')} != submissions-lock {sl_fe.get('generation_status')}"
                )

    if errors:
        print("\n[FAILED] 证据包零信任核验未通过：")
        for e in errors:
            print(" -", e)
        sys.exit(1)

    print(
        f"\n[ALL PASSED] 共核验 {len(seen_tids)} 个真实独立沙盒会话、加盐承诺闭合、零品牌/免责页泄漏、加权算分与严格引文门禁 100% 通过！"
    )


def main() -> None:
    ap = argparse.ArgumentParser(description="BidBench v2 评标证据包离线硬核验脚本")
    ap.add_argument("--out-dir", required=True, help="orchestrator.py 输出目录")
    ap.add_argument("--case-dir", type=Path, default=None, help="可选：绑定目标场次目录以执行跨场防重放与 submissions-lock 原件指纹对账")
    ap.add_argument("--min-quote-hit-rate", type=float, default=90.0, help="最低严格引文命中率门禁（默认 90.0%）")
    args = ap.parse_args()
    verify_bundle(
        Path(args.out_dir).resolve(),
        min_quote_hit_rate=args.min_quote_hit_rate,
        case_dir=args.case_dir.resolve() if args.case_dir else None,
    )


if __name__ == "__main__":
    main()
