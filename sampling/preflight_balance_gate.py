#!/usr/bin/env python3
"""BidBench 开赛前 5 家专号「至少冗余 1 个标书（可用余额 >= 2 本顶配标书）」前置硬门禁（preflight_balance_gate.py）。

设计目标：
1. 每次盲抽开题（run_daily_draw.py）及点击“开始生成”签收（recheck_history_reference.py）之前强制执行；
2. 要求 5 家参评软件当前可用额度必须满足：
       当前可用余额 >= max(2 * 历史单场最大实扣消耗, 2 * 标准 250 页顶配单本基线)
   即：扣除本场预计消耗 1 本标书后，账面必须**至少还冗余 >= 1 本完整顶配标书的额度**，
   彻底杜绝大页数标书写到一半因字数/次数/喜币/灵感点不足中途断粮炸场；
3. 支持自动换算「万字 <-> 字」、核验会员/月卡到期日（如 `至2027-01-03`），并可选通过 CDP (`127.0.0.1:9222`)
   只读巡检常驻 Chrome 中 5 家工作台的实时登录状态（绝不调用 launch_persistent_context 破坏 Keychain）。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent

# 5 家标准 250 页顶配标书「单本（1.0 本）」保底消耗基线（实际门禁取 max(历史最大实扣, 单本基线) * 2.0）
# 统一归一化计量键：
#   - xique:      {"喜币": 450.0}
#   - lianqi:     {"字": 180_000.0, "灵感点": 600.0}
#   - taitoubiao: {"次": 1.0}
#   - xiaoxiao:   {"字": 150_000.0}
#   - zblh:       {"字": 180_000.0}
BASELINE_SINGLE_BID_COST: dict[str, dict[str, float]] = {
    "xique": {"喜币": 450.0},
    "lianqi": {"字": 180_000.0, "灵感点": 600.0},
    "taitoubiao": {"次": 1.0},
    "xiaoxiao": {"字": 150_000.0},
    "zblh": {"字": 180_000.0},
}

VENDOR_DISPLAY_NAMES: dict[str, str] = {
    "xique": "喜鹊标书AI",
    "lianqi": "链企AI",
    "taitoubiao": "钛投标",
    "xiaoxiao": "小晓AI标书精灵",
    "zblh": "智标领航",
}

VENDOR_URLS: dict[str, str] = {
    "xique": "https://www.xiquebiaoshu.com/create",
    "lianqi": "https://biaoshu.lianqiai.cn/",
    "taitoubiao": "https://taitoubiao.com/home",
    "xiaoxiao": "https://biaoshu.xiaoxiaoai.cn/sys/write",
    "zblh": "https://www.zblh.cn/infoManageSystem/homePage",
}

DEFAULT_MIN_BIDS_MULTIPLIER = 2.0  # 本场 1 本 + 至少冗余 1 本 = 2.0 本

_RAW_QTY_RE = re.compile(r"(?<!已用)(?<!共)(\d+(?:,\d{3,4})*(?:\.\d+)?)\s*(喜币|万字|字|灵感点|次|篇|份|元|积分|点)")
_EXPIRY_DATE_RE = re.compile(r"至\s*(\d{4}-\d{2}-\d{2})")


def extract_normalized_quantities(balance_str: str | None) -> dict[str, float]:
    """解析余额文本中的数值并归一化单位（`万字` 自动乘以 10,000 归并为 `字`，剔除括号内 `已用X/共Y` 干扰）。"""
    if not balance_str:
        return {}
    cleaned = re.sub(r"[（(][^）)]*?(?:已用|共\s*\d+)[^）)]*?[）)]", "", balance_str)
    out: dict[str, float] = {}
    for m in _RAW_QTY_RE.finditer(cleaned):
        val = float(m.group(1).replace(",", ""))
        unit = m.group(2)
        if unit == "万字":
            norm_u, norm_v = "字", val * 10_000.0
        elif unit in ("份", "篇"):
            norm_u, norm_v = "次", val
        else:
            norm_u, norm_v = unit, val
        if norm_u not in out:
            out[norm_u] = norm_v
    return out


def extract_expiry_date(balance_str: str | None) -> date | None:
    if not balance_str:
        return None
    m = _EXPIRY_DATE_RE.search(balance_str)
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def _fmt_unit_val(unit: str, val: float) -> str:
    if unit == "字" and val >= 10_000:
        return f"{val / 10_000.0:.2f}万字({int(round(val)):,}字)"
    if abs(val - round(val)) < 1e-6:
        return f"{int(round(val))}{unit}"
    return f"{val:.2f}{unit}"


def collect_historical_max_single_bid_cost(cases_root: Path) -> dict[str, dict[str, float]]:
    """扫描历史已完赛正式场次，统计每家单场最大真实扣减量（无场地充值时 before - after）。"""
    max_costs: dict[str, dict[str, float]] = {vid: {} for vid in BASELINE_SINGLE_BID_COST}
    if not cases_root.is_dir():
        return max_costs

    for d in sorted(cases_root.iterdir()):
        cp = d / "case-config.json"
        lp = d / "submissions-lock.json"
        if not (d.is_dir() and cp.is_file()):
            continue
        try:
            cfg = json.loads(cp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if cfg.get("season_track") == "pilot_calibration_v0":
            continue

        entries: list[dict[str, Any]] = []
        if lp.is_file():
            try:
                entries = json.loads(lp.read_text(encoding="utf-8")).get("entries", [])
            except Exception:
                entries = []
        if not entries:
            entries = cfg.get("contestants") or cfg.get("products") or []

        for ent in entries:
            vid = str(ent.get("id") or ent.get("vendor_id") or "").strip()
            if vid not in max_costs or ent.get("in_match_recharge_note"):
                continue
            q_bef = extract_normalized_quantities(str(ent.get("balance_before") or ""))
            q_aft = extract_normalized_quantities(str(ent.get("balance_after") or ""))
            for unit, v_bef in q_bef.items():
                if unit in q_aft and v_bef > q_aft[unit]:
                    spent = v_bef - q_aft[unit]
                    max_costs[vid][unit] = max(max_costs[vid].get(unit, 0.0), spent)
    return max_costs


def load_latest_known_balances(cases_root: Path, overrides_path: Path | None = None) -> dict[str, str]:
    """读取最近一场已封存正式赛的 `balance_after` 作为当前账面余额；若提供充值更新文件 `overrides_path` 则覆盖。"""
    latest_seq = -1
    balances: dict[str, str] = {}
    if cases_root.is_dir():
        for d in sorted(cases_root.iterdir()):
            cp = d / "case-config.json"
            lp = d / "submissions-lock.json"
            if not (d.is_dir() and cp.is_file()):
                continue
            try:
                cfg = json.loads(cp.read_text(encoding="utf-8"))
            except Exception:
                continue
            if cfg.get("season_track") == "pilot_calibration_v0":
                continue
            seq = int(cfg.get("match_seq") or 0)
            if seq > latest_seq:
                cand_map: dict[str, str] = {}
                src_entries = (
                    json.loads(lp.read_text(encoding="utf-8")).get("entries", [])
                    if lp.is_file()
                    else (cfg.get("contestants") or [])
                )
                for e in src_entries:
                    vid = str(e.get("id") or e.get("vendor_id") or "").strip()
                    b_aft = str(e.get("balance_after") or "").strip()
                    if vid and b_aft:
                        cand_map[vid] = b_aft
                if cand_map:
                    latest_seq = seq
                    balances = cand_map

    if overrides_path and overrides_path.is_file():
        ov = json.loads(overrides_path.read_text(encoding="utf-8"))
        src_ov = ov.get("balances") if isinstance(ov.get("balances"), dict) else ov
        if isinstance(src_ov, dict):
            for k, v in src_ov.items():
                if isinstance(v, str) and v.strip():
                    balances[str(k)] = v.strip()
                elif isinstance(v, dict) and str(v.get("balance_before") or v.get("current_balance") or "").strip():
                    balances[str(k)] = str(v.get("balance_before") or v.get("current_balance")).strip()
    return balances


def evaluate_vendor_balance_redundancy(
    vendor_id: str,
    balance_str: str,
    *,
    hist_max_costs: dict[str, dict[str, float]] | None = None,
    min_bids_multiplier: float = DEFAULT_MIN_BIDS_MULTIPLIER,
    today: date | None = None,
) -> dict[str, Any]:
    """校验单家余额是否满足 `>= min_bids_multiplier`（默认 2.0 本 = 本场 1 本 + 至少冗余 1 本）。"""
    today_d = today or date.today()
    base_reqs = BASELINE_SINGLE_BID_COST.get(vendor_id, {})
    hist_reqs = (hist_max_costs or {}).get(vendor_id, {})
    raw_s = (balance_str or "").strip()
    parsed_q = extract_normalized_quantities(raw_s)
    exp_d = extract_expiry_date(raw_s)

    deficits: list[str] = []
    unit_checks: list[dict[str, Any]] = []
    est_bids_supported_list: list[float] = []

    if not raw_s:
        deficits.append("余额字符串为空（未录入测前实时余额）")
    if exp_d is not None and exp_d <= today_d:
        deficits.append(f"会员/套餐已到期或今日到期（截止 {exp_d.isoformat()}，当前 {today_d.isoformat()}）")

    for unit, base_1bid in base_reqs.items():
        # 智标领航 2026-12 官网由 V2.2.9（字数制）全站升级切换至星穹企元 Meta·X（积分制）：若账面为积分且无字数，按单本 5000 积分（2本>=10000积分）折算
        if vendor_id == "zblh" and unit == "字" and "字" not in parsed_q and "积分" in parsed_q:
            unit = "积分"
            base_1bid = 5000.0
        eff_1bid = max(base_1bid, float(hist_reqs.get(unit, 0.0)))
        req_total = round(eff_1bid * min_bids_multiplier, 2)
        have_val = parsed_q.get(unit)
        if have_val is None:
            deficits.append(f"未识别到必需额度单位「{unit}」（至少需 {_fmt_unit_val(unit, req_total)}，即 >= {min_bids_multiplier:g} 本水位）")
            est_bids_supported_list.append(0.0)
            unit_checks.append(
                {
                    "unit": unit,
                    "single_bid_cost": eff_1bid,
                    "required_min": req_total,
                    "current": None,
                    "supported_bids": 0.0,
                    "redundancy_bids": -1.0,
                    "ok": False,
                }
            )
        else:
            sup_bids = round(have_val / eff_1bid, 2) if eff_1bid > 0 else 999.0
            red_bids = round(sup_bids - 1.0, 2)
            est_bids_supported_list.append(sup_bids)
            u_ok = have_val + 1e-6 >= req_total
            if not u_ok:
                need_topup = req_total - have_val
                deficits.append(
                    f"「{unit}」不足 {min_bids_multiplier:g} 本安全水位：当前 {_fmt_unit_val(unit, have_val)}"
                    f"（仅够 {sup_bids:.2f} 本，测后冗余 {red_bids:.2f} 本 < 1 本），"
                    f"最低要求 {_fmt_unit_val(unit, req_total)}（至少需补充 {_fmt_unit_val(unit, need_topup)}）"
                )
            unit_checks.append(
                {
                    "unit": unit,
                    "single_bid_cost": eff_1bid,
                    "required_min": req_total,
                    "current": have_val,
                    "supported_bids": sup_bids,
                    "redundancy_bids": red_bids,
                    "ok": u_ok,
                }
            )

    min_supported = min(est_bids_supported_list) if est_bids_supported_list else 0.0
    return {
        "vendor_id": vendor_id,
        "display_name": VENDOR_DISPLAY_NAMES.get(vendor_id, vendor_id),
        "balance_str": raw_s,
        "expiry_date": exp_d.isoformat() if exp_d else None,
        "min_supported_bids": min_supported,
        "redundancy_after_this_match_bids": round(min_supported - 1.0, 2),
        "unit_checks": unit_checks,
        "passed": len(deficits) == 0,
        "deficits": deficits,
    }


def probe_chrome_login_states(cdp_url: str = "http://127.0.0.1:9222") -> dict[str, dict[str, Any]]:
    """通过只读 CDP 探测常驻 Chrome 中 5 家工作台是否处于有效登录态（对含反调试脚本的 xqmeta.com 仅走 /json/list HTTP 元数据零侵入检查）。"""
    import urllib.request

    out: dict[str, dict[str, Any]] = {}
    try:
        targets = json.loads(urllib.request.urlopen(f"{cdp_url.rstrip('/')}/json/list", timeout=3).read().decode("utf-8"))
    except Exception:
        targets = []

    # 先从已打开标签页列表零侵入识别 xqmeta.com（严禁对其挂载 Playwright Runtime.enable 以免触发前端反调试告警）
    for t in targets:
        if t.get("type") != "page":
            continue
        tu = str(t.get("url") or "")
        if "xqmeta.com" in tu.lower():
            out["zblh"] = {
                "logged_in": not any(k in tu.lower() for k in ("/login", "signin")),
                "final_url": tu,
            }
            break

    from playwright.sync_api import sync_playwright

    # 若未开启 xqmeta 标签页，才用 Playwright 巡检缺失项；若已开启 xqmeta 标签页，用原始单标签页 WebSocket 只读检查其余 4 家
    if "zblh" in out:
        domain_map = {
            "xique": "xiquebiaoshu.com",
            "lianqi": "lianqiai.cn",
            "taitoubiao": "taitoubiao.com",
            "xiaoxiao": "xiaoxiaoai.cn",
        }
        for vid, dom in domain_map.items():
            matched_t = next((t for t in targets if t.get("type") == "page" and dom in str(t.get("url") or "").lower()), None)
            if not matched_t:
                out[vid] = {"logged_in": False, "error": "未打开对应工作台标签页"}
            else:
                fu = str(matched_t.get("url") or "")
                expired = any(k in fu.lower() for k in ("/login", "signin", "showlogin=1"))
                out[vid] = {"logged_in": not expired, "final_url": fu}
        return out

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(cdp_url)
        ctx = browser.contexts[0]
        page = ctx.new_page()
        try:
            for vid, url in VENDOR_URLS.items():
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    page.wait_for_timeout(1500)
                    f_url = page.url or ""
                    body_txt = (page.inner_text("body") or "").replace("\n", " ")[:300]
                    expired = (
                        any(k in f_url.lower() for k in ("/login", "signin", "showlogin=1"))
                        or any(k in body_txt for k in ("登录状态已过期", "请重新登录", "微信扫码登录", "立即登录", "欢迎登录"))
                        or (vid == "zblh" and "进入工作台" in body_txt and "登录" in body_txt)
                    )
                    out[vid] = {"logged_in": not expired, "final_url": f_url}
                except Exception as exc:
                    out[vid] = {"logged_in": False, "error": str(exc)[:160]}
        finally:
            page.close()
    return out


def check_all_vendors_balance_gate(
    *,
    cases_root: Path,
    case_dir: Path | None = None,
    balances_override_path: Path | None = None,
    min_bids_multiplier: float = DEFAULT_MIN_BIDS_MULTIPLIER,
    check_chrome: bool = False,
    cdp_url: str = "http://127.0.0.1:9222",
    today: date | None = None,
) -> dict[str, Any]:
    """对全部 5 家标准参评软件执行「至少冗余 1 本标书（>= 2 本水位）」硬门禁核查。"""
    hist_max = collect_historical_max_single_bid_cost(cases_root)
    if case_dir is not None:
        cfg = json.loads((case_dir / "case-config.json").read_text(encoding="utf-8"))
        bal_map = {
            str(c.get("id") or ""): str(c.get("balance_before") or "").strip()
            for c in (cfg.get("contestants") or cfg.get("products") or [])
        }
    else:
        default_ov = balances_override_path or (cases_root.resolve().parent / "runs" / "current_balances.json")
        bal_map = load_latest_known_balances(cases_root, default_ov if default_ov.is_file() else None)

    chrome_states = probe_chrome_login_states(cdp_url) if check_chrome else {}

    vendor_results: list[dict[str, Any]] = []
    failed_vendors: list[str] = []
    for vid in ("xique", "lianqi", "taitoubiao", "xiaoxiao", "zblh"):
        res = evaluate_vendor_balance_redundancy(
            vid,
            bal_map.get(vid, ""),
            hist_max_costs=hist_max,
            min_bids_multiplier=min_bids_multiplier,
            today=today,
        )
        if check_chrome:
            c_st = chrome_states.get(vid, {"logged_in": False})
            res["chrome_login"] = c_st
            if not c_st.get("logged_in"):
                res["passed"] = False
                res["deficits"].append(f"常驻 Chrome 登录态已掉线或未登录（当前跳转: {c_st.get('final_url') or c_st.get('error')}）")
        if not res["passed"]:
            failed_vendors.append(res["display_name"])
        vendor_results.append(res)

    return {
        "checked_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "min_bids_required": min_bids_multiplier,
        "min_redundancy_bids_required": round(min_bids_multiplier - 1.0, 2),
        "all_passed": len(failed_vendors) == 0,
        "failed_vendors": failed_vendors,
        "vendors": vendor_results,
    }


def assert_preflight_balance_gate(
    *,
    cases_root: Path,
    case_dir: Path | None = None,
    balances_override_path: Path | None = None,
    min_bids_multiplier: float = DEFAULT_MIN_BIDS_MULTIPLIER,
    check_chrome: bool = False,
) -> dict[str, Any]:
    rep = check_all_vendors_balance_gate(
        cases_root=cases_root,
        case_dir=case_dir,
        balances_override_path=balances_override_path,
        min_bids_multiplier=min_bids_multiplier,
        check_chrome=check_chrome,
    )
    if not rep["all_passed"]:
        lines = [
            f"[开赛前余额冗余硬门禁阻断] 要求每家可用余额至少够写 {min_bids_multiplier:g} 本标书（本场 1 本 + 至少冗余 1 本），以下参评方未达标："
        ]
        for v in rep["vendors"]:
            if not v["passed"]:
                lines.append(f"  ❌ {v['display_name']} (当前账面: '{v['balance_str'] or '未登记'}'): " + "；".join(v["deficits"]))
        lines.append("请先完成充值/登录并更新最新余额（或写入 runs/current_balances.json）后再启动开抽/发车！")
        raise RuntimeError("\n".join(lines))
    return rep


def main() -> None:
    ap = argparse.ArgumentParser(description="BidBench 开赛前 5 家专号余额「至少冗余 1 本标书（>=2 本水位）」硬门禁")
    ap.add_argument("--cases-root", type=Path, default=REPO_ROOT / "cases", help="历史场次根目录（默认 cases/）")
    ap.add_argument("--case-dir", type=Path, default=None, help="可选：核验指定新场次 case-config.json 中的 balance_before")
    ap.add_argument("--balances-json", type=Path, default=None, help="可选：充值后最新余额覆盖 JSON（默认读取 runs/current_balances.json）")
    ap.add_argument("--min-bids", type=float, default=DEFAULT_MIN_BIDS_MULTIPLIER, help="最低可支撑标书倍数（默认 2.0 = 本场 1 本 + 冗余 1 本）")
    ap.add_argument("--check-chrome", action="store_true", help="同步通过 CDP (127.0.0.1:9222) 只读检查常驻 Chrome 5 家登录状态")
    args = ap.parse_args()

    rep = check_all_vendors_balance_gate(
        cases_root=args.cases_root.resolve(),
        case_dir=args.case_dir.resolve() if args.case_dir else None,
        balances_override_path=args.balances_json.resolve() if args.balances_json else None,
        min_bids_multiplier=args.min_bids,
        check_chrome=args.check_chrome,
    )
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    if not rep["all_passed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
