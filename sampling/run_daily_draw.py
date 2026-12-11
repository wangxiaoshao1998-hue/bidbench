#!/usr/bin/env python3
"""BidBench 每日公平抽题一键执行与实时录像系统（v1.0）。

功能全链路：
1. 调用千里马公开 MCP（search_projects）拉取前一日全量合规招标公告（低并发 + 缺页自动重试）；
2. 生成去重升序 pool.csv，计算 SHA-256，在未来一期 drand 开奖前写入 commitment.json；
3. 实时倒计时等待该未来 drand 期号产生，同时向 api.drand.sh 与 api2.drand.sh 双节点验签；
4. 按开源确定性算法全排列，严格从顺位 #1 开始逐条下载附件、抽正文、渲染 PDF 评分页、对照四条硬标准判定；
5. 凑满 5 题立即止步，写入完整复核包并自动运行 recheck.py --online 自检；
6. 全过程同步录制 1:1 原速未剪辑《全程实录.mp4》（左屏实时卡片与真实评分页 + 右屏真实终端请求流）；
7. 完成后自动生成配音版《总结录像.mp4》与《总结录像.srt》。

使用前请先设置环境变量（严禁硬编码 Key）：
    export QIANLIMA_API_KEY="qlm_你的密钥"
    /opt/homebrew/bin/python3 sampling/run_daily_draw.py --date 2026-11-30
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import http.server
import json
import os
import re
import secrets
import shutil
import socketserver
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from config import (
    DRAND_HOSTS,
    DRAND_NETWORK,
    MAX_INSPECT,
    MCP_URL,
    PROTOCOL_VERSION,
    TARGET_SELECTED,
    build_query_params,
    drand_round_time,
    draw_sort_key,
    next_future_drand_round,
    sha256_bytes,
    sha256_file,
)
from doc_inspector import ensure_pdf_helper, inspect_tender_document, pick_primary_attachment
from make_summary_video import generate_summary_video, load_run_data
from preflight_balance_gate import assert_preflight_balance_gate
from timestamp_proof import (
    DEFAULT_CNB_REPO,
    create_cnb_precommit_issue,
    create_github_precommit_issue,
    git_commit_and_push_cnb,
    post_cnb_result_comment,
    post_github_result_comment,
    stamp_file_rfc3161,
)

CST = timezone(timedelta(hours=8))
FFMPEG = "/opt/homebrew/bin/ffmpeg"


def now_cst() -> datetime:
    return datetime.now(CST)


def fmt_cst(ts: float | None = None, ms: bool = False) -> str:
    dt = datetime.fromtimestamp(ts, CST) if ts is not None else now_cst()
    return dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] if ms else dt.strftime("%Y-%m-%d %H:%M:%S")


def sanitize_filename(name: str, max_len: int = 80) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', "_", name).strip()
    if len(cleaned) <= max_len:
        return cleaned
    stem, ext = os.path.splitext(cleaned)
    return stem[: max_len - len(ext)] + ext


class LiveState:
    """线程安全的实时审计状态对象，供本地网页与终端日志同步读取。"""

    def __init__(
        self,
        target_date: str,
        target_selected: int = TARGET_SELECTED,
        covered_dates: list[str] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self.t0 = time.monotonic()
        self.data: dict[str, Any] = {
            "protocol_version": PROTOCOL_VERSION,
            "target_date": target_date,
            "covered_dates": list(covered_dates or [target_date]),
            "target_selected": target_selected,
            "stage": 1,
            "selected_count": 0,
            "inspected_count": 0,
            "done": False,
            "error": None,
            "pool_progress": {"done_pages": 0, "total_pages": 0, "fetched_rows": 0, "row_count": 0, "retries": 0},
            "commitment": {},
            "cnb_status": "",
            "tsa_status": "",
            "countdown_sec": 0.0,
            "beacon": {},
            "top_preview": [],
            "current_item": {},
            "selected": [],
            "recheck_passed": False,
            "logs": [],
        }

    def log(self, msg: str, kind: str = "info") -> None:
        ts = now_cst().strftime("%H:%M:%S.%f")[:-3]
        print(f"[{ts}] {msg}", flush=True)
        with self._lock:
            self.data["logs"].append({"ts": ts, "msg": msg, "kind": kind})
            if len(self.data["logs"]) > 400:
                self.data["logs"] = self.data["logs"][-400:]

    def update(self, **kwargs: Any) -> None:
        with self._lock:
            self.data.update(kwargs)

    def update_pool(self, **kwargs: Any) -> None:
        with self._lock:
            self.data["pool_progress"].update(kwargs)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            snap = dict(self.data)
            snap["logs"] = list(self.data["logs"])
            snap["pool_progress"] = dict(self.data["pool_progress"])
            snap["current_item"] = dict(self.data["current_item"])
            snap["selected"] = list(self.data["selected"])
        elapsed = int(time.monotonic() - self.t0)
        snap["beijing_now"] = now_cst().strftime("%Y-%m-%d %H:%M:%S")
        snap["elapsed_str"] = f"{elapsed // 60:02d}:{elapsed % 60:02d}"
        return snap


class QianlimaMCPClient:
    def __init__(self, api_key: str, state: LiveState) -> None:
        self.api_key = api_key
        self.state = state
        self._req_id = 0
        self._lock = threading.Lock()

    def call(self, tool_name: str, arguments: dict[str, Any], quiet: bool = False) -> dict[str, Any]:
        with self._lock:
            self._req_id += 1
            rid = self._req_id
        payload = {
            "jsonrpc": "2.0",
            "id": rid,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
        if not quiet:
            brief_args = {k: v for k, v in arguments.items() if k in ("currentPage", "numPerPage", "id", "beginTime", "endTime", "procurementMethods")}
            self.state.log(f">>> POST {MCP_URL} [{tool_name}] {json.dumps(brief_args, ensure_ascii=False)}", "req")
        t0 = time.monotonic()
        req = urllib.request.Request(
            MCP_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=35) as resp:
            status = resp.status
            body = json.loads(resp.read().decode("utf-8"))
        dt = time.monotonic() - t0
        sc = body.get("result", {}).get("structuredContent", {})
        api_resp = sc.get("apiResponse") or {}
        if not quiet:
            code = api_resp.get("code", status)
            self.state.log(f"<<< HTTP {status} | code={code} | {dt:.2f}s", "ok" if code == 200 else "warn")
        return sc


def fetch_drand_dual_nodes(round_num: int, state: LiveState) -> dict[str, Any]:
    """同时向两个独立公开 drand 节点拉取指定期号，校验完全一致且 SHA-256(signature) == randomness。"""
    results: dict[str, dict[str, Any]] = {}
    for host in DRAND_HOSTS:
        url = f"https://{host}/public/{round_num}"
        last_err: Exception | None = None
        for attempt in range(1, 15):
            try:
                state.log(f">>> GET {url} (尝试 #{attempt})", "req")
                req = urllib.request.Request(url, headers={"User-Agent": "BidBench-DailyDraw/1.0"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    d = json.loads(resp.read().decode("utf-8"))
                if int(d.get("round", -1)) == round_num:
                    state.log(f"<<< {host} 200 OK | round={d['round']} | rand={d['randomness'][:16]}...", "ok")
                    results[host] = d
                    break
            except Exception as e:
                last_err = e
                time.sleep(1.5)
        if host not in results:
            raise RuntimeError(f"无法从 {host} 获取 drand 第 {round_num} 期：{last_err}")

    primary = results[DRAND_HOSTS[0]]
    for host in DRAND_HOSTS[1:]:
        other = results[host]
        for k in ("round", "randomness", "signature", "previous_signature"):
            if primary[k] != other[k]:
                raise RuntimeError(f"双节点 drand 结果不一致：{host} 字段 {k} 不匹配")

    sig_digest = sha256_bytes(bytes.fromhex(primary["signature"]))
    if sig_digest != primary["randomness"]:
        raise RuntimeError("drand 签名 SHA-256 与 randomness 不匹配！")
    state.log("双节点比对 100% 一致，且 SHA-256(signature) == randomness 验签通过 ✅", "ok")
    return primary


def start_live_server(state: LiveState, preview_dir: Path) -> tuple[socketserver.TCPServer, int]:
    html_bytes = (HERE / "live_console.html").read_bytes()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html_bytes)
            elif path == "/state.json":
                payload = json.dumps(state.snapshot(), ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(payload)
            elif path.startswith("/previews/"):
                fname = Path(path).name
                fp = preview_dir / fname
                if fp.exists():
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.end_headers()
                    self.wfile.write(fp.read_bytes())
                else:
                    self.send_response(404)
                    self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()

    class ThreadingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    srv = ThreadingServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


def write_markdown_reports(
    out_dir: Path,
    commitment: dict[str, Any],
    beacon: dict[str, Any],
    report: dict[str, Any],
) -> None:
    td = commitment["target_date"]
    covered = commitment.get("covered_dates") or [td]
    span_str = f"{td} 全天" if len(covered) <= 1 else f"{covered[0]} 至 {covered[-1]}（共 {len(covered)} 个自然日合池）"
    sel = report["selected"]
    insp = report["inspected"]

    # 1. 逐次查验.md
    lines = [
        f"# BidBench 公开抽题逐次查验记录（{td}）",
        "",
        f"- **协议版本**：`{commitment['protocol_version']}`",
        f"- **候选池覆盖区间**：{span_str}",
        f"- **候选唯一总数**：`{commitment['pool_count']}` 条（`pool.csv` SHA-256：`{commitment['pool_sha256']}`）",
        f"- **开奖前封存时间**：`{commitment['committed_at_cst']}`（早于开奖时间 `{commitment['target_round_time_cst']}`）",
        f"- **全球公证号**：`drand` 主网第 `{beacon['round']}` 期（`randomness = {beacon['randomness']}`）",
        f"- **核验统计**：按确定性排序严格从顺位 `#1` 逐条验件，共验 `{len(insp)}` 条，入选 `{len(sel)}/{commitment['target_selected']}` 题。",
        "",
        "## 入选项目总表",
        "",
        "| 题号 | 抽签顺位 | 千里马信息 ID | 地区 | 采购类型 | 项目标题 | 主附件 |",
        "|---:|---:|---:|---|---|---|---|",
    ]
    for i, s in enumerate(sel, 1):
        lines.append(
            f"| {i} | #{s['rank']} | `{s['info_id']}` | {s.get('area_name', '')} | {s.get('category', '')} | {s['title']} | `{s.get('inspected_file', '')}` |"
        )

    lines.extend(["", "## 逐条验件详情（含所有入选与跳过底证）", ""])
    for item in insp:
        tag = "✅ 入选" if item["verdict"] == "入选" else "⏭ 跳过"
        lines.append(f"### 顺位 #{item['rank']} · {tag} · ID `{item['info_id']}` · {item['title']}")
        lines.append(f"- **地区 / 采购人**：{item.get('area_name', '')} ｜ {item.get('purchasing_unit') or '详见正文'}")
        lines.append(f"- **主附件**：`{item.get('inspected_file', '无')}`（SHA-256：`{item.get('primary_file_sha256', '无')}`）")
        gates = item.get("gates", {})
        g_parts = [
            f"门槛1正文：{'通过' if gates.get('gate1_tender_body') else '未过'}",
            f"门槛2技术标：{'通过' if gates.get('gate2_tech_requirement') else '未过'}",
            f"门槛3评分表：{'通过' if gates.get('gate3_scoring_criteria') else '未过'}",
            f"门槛4可读去重：{'通过' if gates.get('gate4_readable_unique') else '未过'}",
        ]
        if "gate5_budget_floor" in gates:
            g_parts.append(f"门槛5预算≥30万：{'通过' if gates.get('gate5_budget_floor') else '未过'}")
        if "gate6_scorable_tech_floor" in gates:
            g_parts.append(f"门槛6可评技术≥30分：{'通过' if gates.get('gate6_scorable_tech_floor') else '未过'}")
        g_str = " ｜ ".join(g_parts)
        lines.append(f"- **门禁判定**：{g_str}")
        lines.append(f"- **判定依据**：{item['reason']}")
        ev = item.get("evidence", {})
        if ev.get("score_snippet"):
            lines.append(f"- **评分标准摘录（{ev.get('score_location', '')}）**：`{ev['score_snippet']}`")
        if ev.get("points_snippet"):
            lines.append(f"- **分值条款摘录（{ev.get('points_location', '')}）**：`{ev['points_snippet']}`")
        if ev.get("budget_snippet"):
            lines.append(f"- **预算/限价摘录（{ev.get('budget_location', '')}）**：`{ev['budget_snippet']}`")
        if item.get("package_assignment"):
            pkg = item["package_assignment"]
            lines.append(
                f"- **多标包自动定包**：检测到 {pkg['detected_packages']}，由同一种子确定性选定 **{pkg['selected_package']}**（`{pkg['method']}`）"
            )
        lines.append("")

    (out_dir / "逐次查验.md").write_text("\n".join(lines), encoding="utf-8")

    # 2. 每日摘要.md
    summary_lines = [
        f"# BidBench 公开抽题结果卡 · {td}",
        "",
        f"本期从 **{span_str}** 符合公开口径的 **{commitment['pool_count']:,}** 条带附件招标公告中，先封存完整名单指纹（`{commitment['pool_sha256'][:16]}...`），待 `drand` 主网第 **{beacon['round']}** 期开奖并双节点验签后全量等概率排序；严格从顺位 `#1` 起按六条纸面硬门槛（本地前五门槛 + 云端门槛 6）逐条开件核验，共验 **{len(insp)}** 条，确定 **{len(sel)}** 道正式测试项目：",
        "",
    ]
    for i, s in enumerate(sel, 1):
        summary_lines.append(
            f"{i}. **{s['title']}**（千里马 ID：`{s['info_id']}` · 抽签顺位 `#{s['rank']}` · {s.get('area_name', '')} · {s.get('category', '')}）"
        )
    summary_lines.extend(
        [
            "",
            "---",
            "- **独立摇号复算**：在本目录执行 `python3 recheck.py --online`",
        ]
    )
    if (out_dir / "全程实录.mp4").exists():
        summary_lines.append("- **抽题教学演示实录**：`全程实录.mp4`")
    if (out_dir / "总结录像.mp4").exists():
        summary_lines.append("- **语音总结视频**：`总结录像.mp4`（字幕 `总结录像.srt`）")
    (out_dir / "每日摘要.md").write_text("\n".join(summary_lines), encoding="utf-8")


def run_pipeline(args: argparse.Namespace, api_key: str, out_dir: Path, state: LiveState) -> None:
    try:
        ensure_pdf_helper()
        out_dir.mkdir(parents=True, exist_ok=True)
        att_dir = out_dir / "attachments"
        preview_dir = out_dir / "previews"
        att_dir.mkdir(exist_ok=True)
        preview_dir.mkdir(exist_ok=True)

        client = QianlimaMCPClient(api_key, state)
        covered_dates: list[str] = list(getattr(args, "covered_dates", None) or [args.date])
        date_range_label = (
            covered_dates[0]
            if len(covered_dates) == 1
            else f"{covered_dates[0]}..{covered_dates[-1]}"
        )
        state.log(f"启动 BidBench 公证盲抽 {PROTOCOL_VERSION} | 覆盖日期池 {date_range_label}（共 {len(covered_dates)} 天）", "ok")
        state.log("鉴权头已加载（Authorization: Bearer qlm_****），凭据绝不写入日志或文件", "info")

        # ==================== 阶段 1：按自然日分片全量拉取候选池（突破单次 20,000 条分页上限） ====================
        state.update(stage=1)
        by_id: dict[int, dict[str, Any]] = {}
        total_api_reported = 0
        retry_counter = 0
        retry_lock = threading.Lock()
        query_params_list: list[dict[str, Any]] = []

        for day_idx, day_str in enumerate(covered_dates, 1):
            day_qp = build_query_params(day_str)
            query_params_list.append(day_qp)
            sc1 = client.call("search_projects", {**day_qp, "currentPage": 1})
            d1 = sc1.get("apiResponse", {}).get("data") or {}
            row_count = int(d1.get("rowCount", 0))
            page_count = int(d1.get("pageCount", 0))
            if row_count == 0 or page_count == 0:
                if len(covered_dates) == 1:
                    raise RuntimeError(f"{day_str} 检索返回 0 条公告，请检查日期或接口状态")
                state.log(f"[{day_str}] 当日无公开匹配公告（0 条），继续下一自然日…", "warn")
                continue
            if row_count > 20000:
                raise RuntimeError(f"{day_str} 单日结果 {row_count} 超出单次 20,000 分页上限，须切换分时段拉取")

            total_api_reported += row_count
            page_results: dict[int, list[dict[str, Any]]] = {1: list(d1.get("list") or [])}
            state.update_pool(
                done_pages=1,
                total_pages=page_count,
                fetched_rows=len(by_id) + len(page_results[1]),
                row_count=total_api_reported,
                retries=retry_counter,
            )
            state.log(
                f"[{day_idx}/{len(covered_dates)} · {day_str}] 第 1/{page_count} 页完成：单日总计 {row_count} 条",
                "ok",
            )

            def fetch_one_page(page_no: int, qp: dict[str, Any] = day_qp, expected_pc: int = page_count, expected_rc: int = row_count) -> tuple[int, list[dict[str, Any]], int]:
                nonlocal retry_counter
                for attempt in range(1, 6):
                    try:
                        sc = client.call("search_projects", {**qp, "currentPage": page_no}, quiet=True)
                        d = sc.get("apiResponse", {}).get("data") or {}
                        lst = list(d.get("list") or [])
                        cur_pc = int(d.get("pageCount", expected_pc))
                        if page_no < cur_pc and len(lst) < 100:
                            with retry_lock:
                                retry_counter += 1
                                state.update_pool(retries=retry_counter)
                            state.log(f"[重试] {day_str} 第 {page_no} 页仅返回 {len(lst)} 条（应为 100），第 {attempt} 次重拉…", "warn")
                            time.sleep(1.2 * attempt)
                            continue
                        return page_no, lst, int(d.get("rowCount", expected_rc))
                    except Exception as exc:
                        with retry_lock:
                            retry_counter += 1
                            state.update_pool(retries=retry_counter)
                        state.log(f"[重试] {day_str} 第 {page_no} 页异常：{exc}，第 {attempt} 次重拉…", "warn")
                        time.sleep(1.5 * attempt)
                raise RuntimeError(f"{day_str} 第 {page_no} 页连续 5 次拉取未满页或失败，中止以保障名单完整")

            if page_count > 1:
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool_ex:
                    futs = [pool_ex.submit(fetch_one_page, p) for p in range(2, page_count + 1)]
                    done_n = 1
                    for fut in concurrent.futures.as_completed(futs):
                        pno, items, _latest_rc = fut.result()
                        page_results[pno] = items
                        done_n += 1
                        fetched_sum = len(by_id) + sum(len(v) for v in page_results.values())
                        state.update_pool(done_pages=done_n, fetched_rows=fetched_sum, row_count=total_api_reported)
                        if done_n % 6 == 0 or done_n == page_count:
                            state.log(f"[{day_str}] 拉池进度：{done_n}/{page_count} 页 | 累计条目 {fetched_sum}", "info")

            for pno in sorted(page_results.keys()):
                for it in page_results[pno]:
                    by_id[int(it["id"])] = it

        if not by_id:
            raise RuntimeError(f"{date_range_label} 区间检索合计 0 条公告，中止抽题")
        row_count = total_api_reported
        query_params = query_params_list[0] if len(query_params_list) == 1 else {"sliding_window_days": covered_dates, "daily_queries": query_params_list}
        unique_ids = sorted(by_id.keys())
        pool_path = out_dir / "pool.csv"
        with pool_path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["seq", "info_id", "title", "purchasing_unit", "area_name", "publish_time", "budget_amount", "info_type"])
            for seq, pid in enumerate(unique_ids, 1):
                it = by_id[pid]
                writer.writerow(
                    [
                        seq,
                        pid,
                        it.get("title") or "",
                        it.get("purchasingUnit") or "",
                        it.get("areaName") or "",
                        it.get("publishTime") or "",
                        it.get("budgetAmount") or "",
                        it.get("infoType") or "",
                    ]
                )
        pool_sha = sha256_file(pool_path)
        state.log(f"全天名单拉齐：唯一 ID 共 {len(unique_ids)} 条（接口报告 {row_count} 条，重试 {retry_counter} 次）", "ok")
        state.log(f"pool.csv SHA-256 = {pool_sha}", "hash")

        # 复制独立复算脚本并计算脚本指纹
        recheck_dst = out_dir / "recheck.py"
        shutil.copy2(HERE / "recheck.py", recheck_dst)
        script_sha = sha256_file(recheck_dst)

        # ==================== 阶段 2：开奖前封存承诺 + 实时等待未来 drand 期号 ====================
        now_unix = time.time()
        if args.target_round:
            target_round = int(args.target_round)
            round_ts = drand_round_time(target_round)
            precommit_strict = now_unix < round_ts
        else:
            target_round, round_ts = next_future_drand_round(now_unix, min_lead_seconds=args.lead_seconds)
            precommit_strict = True

        pool_salt_hex = secrets.token_hex(32)
        salted_pool_commitment_sha256 = sha256_bytes(f"{pool_salt_hex}|{pool_sha}".encode("ascii"))
        launch_deadline_unix = round_ts + 20 * 60
        settlement_deadline_unix = launch_deadline_unix + 120 * 60
        judge_git_commit_sha = resolve_public_judge_commit_sha(
            github_repo=getattr(args, "github_repo", "wangxiaoshao1998-hue/bidbench"),
            explicit_sha=getattr(args, "judge_commit_sha", None),
        )

        commitment = {
            "protocol_version": PROTOCOL_VERSION,
            "match_seq": getattr(args, "match_seq", None),
            "judge_git_commit_sha": judge_git_commit_sha,
            "target_date": args.date,
            "covered_dates": covered_dates,
            "query_params": query_params,
            "api_reported_row_count": row_count,
            "pool_count": len(unique_ids),
            "pool_sha256": pool_sha,
            "pool_salt_hex": pool_salt_hex,
            "salted_pool_commitment_sha256": salted_pool_commitment_sha256,
            "script_sha256": script_sha,
            "target_selected": args.target_selected,
            "max_inspect": args.max_inspect,
            "drand_network": DRAND_NETWORK,
            "drand_hosts": list(DRAND_HOSTS),
            "target_round": target_round,
            "target_round_unix": round_ts,
            "target_round_time_cst": fmt_cst(round_ts),
            "launch_window_deadline_cst": fmt_cst(launch_deadline_unix),
            "settlement_deadline_cst": fmt_cst(settlement_deadline_unix),
            "committed_at_unix": round(now_unix, 3),
            "committed_at_cst": fmt_cst(now_unix, ms=True),
            "precommit_strict": precommit_strict,
        }
        commitment_path = out_dir / "commitment.json"
        commitment_path.write_text(json.dumps(commitment, ensure_ascii=False, indent=2), encoding="utf-8")

        # v2.0 先挂加密承诺指纹、后揭题：开奖前公网仅推送加盐承诺指纹、唯一场号、评委代码版本与截止时点，暂不公开明文 pool.csv 防提前算题
        public_precommit = {
            "protocol_version": PROTOCOL_VERSION,
            "match_seq": getattr(args, "match_seq", None),
            "judge_git_commit_sha": judge_git_commit_sha,
            "target_date": args.date,
            "covered_dates": covered_dates,
            "pool_count": len(unique_ids),
            "salted_pool_commitment_sha256": salted_pool_commitment_sha256,
            "script_sha256": script_sha,
            "drand_network": DRAND_NETWORK,
            "target_round": target_round,
            "target_round_unix": round_ts,
            "target_round_time_cst": fmt_cst(round_ts),
            "launch_window_deadline_cst": fmt_cst(launch_deadline_unix),
            "settlement_deadline_cst": fmt_cst(settlement_deadline_unix),
            "committed_at_unix": round(now_unix, 3),
            "committed_at_cst": fmt_cst(now_unix, ms=True),
        }
        public_precommit_path = out_dir / "public-precommit.json"
        public_precommit_path.write_text(json.dumps(public_precommit, ensure_ascii=False, indent=2), encoding="utf-8")

        state.update(
            stage=2,
            commitment=commitment,
            tsa_status="⏳ 正在申请权威 RFC 3161 时间戳公章…",
            cnb_status=(
                "⏳ 正在向公网仓库发布开奖前加密指纹承诺 Issue…"
                if (args.cnb_token or (getattr(args, "github_repo", "").strip() and not getattr(args, "allow_offline_precommit", False)))
                else "离线演练模式（跳过公网推送）"
            ),
            countdown_sec=max(0.0, round_ts - time.time()),
        )
        state.log(
            f"已写入 commitment.json & public-precommit.json！锁定未来 drand 第 {target_round} 期（开奖时刻 {commitment['target_round_time_cst']}）",
            "hash",
        )

        # 2A. 对开奖前即可公开的 public-precommit.json 申请单权威 RFC 3161 时间戳公章（第二家 CA 作故障自动主备切换）
        stamp_target = commitment_path if getattr(args, "reveal_immediately", False) else public_precommit_path
        stamp_prefix = "commitment" if getattr(args, "reveal_immediately", False) else "precommit"
        tsa_records = stamp_file_rfc3161(stamp_target, out_dir, state.log, prefix=stamp_prefix, stop_after_first=True)
        valid_tsa = [
            r for r in tsa_records if r.get("verified_ok") and r.get("stamped_at_unix") and float(r["stamped_at_unix"]) < round_ts
        ]
        if precommit_strict and not valid_tsa:
            raise RuntimeError("未能赶在目标 drand 期号开奖前取得任何通过根证书验签的 RFC 3161 权威公章，中止本轮开抽（零污染，可安全重跑）！")
        if tsa_records:
            (out_dir / "tsa-timestamps.json").write_text(
                json.dumps(tsa_records, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            ok_names = " + ".join(r["provider"] for r in valid_tsa)
            state.update(tsa_status=f"✅ {ok_names or 'TSA'} 公章已签发 ({tsa_records[0]['stamped_at_utc']})")
        else:
            state.update(tsa_status="⚠️ TSA 暂不可用")

        # 2B. 开奖前公网登记承诺：优先向干净的 GitHub 公开仓库创建服务器时间戳封存 Issue（外部零令牌可查），若配 CNB_TOKEN 则同步双推 CNB；
        #     正式赛 (--match-seq >= 1) 严禁静默退化为仅存本地硬盘！
        if getattr(args, "reveal_immediately", False):
            pre_files = [
                pool_path,
                commitment_path,
                public_precommit_path,
                recheck_dst,
                out_dir / "tsa-timestamps.json",
            ] + list(out_dir.glob("*.tsr"))
            precommit_for_issue = commitment
        else:
            pre_files = [
                public_precommit_path,
                recheck_dst,
                out_dir / "tsa-timestamps.json",
            ] + list(out_dir.glob("precommit_*.tsr"))
            precommit_for_issue = {**public_precommit, "pool_sha256": f"SEALED_UNTIL_SUBMISSION_LOCK:{salted_pool_commitment_sha256}"}

        gh_repo_target = str(getattr(args, "github_repo", "") or "").strip()
        offline_precommit = bool(getattr(args, "allow_offline_precommit", False))
        public_anchor_recorded = False

        if gh_repo_target and not offline_precommit and is_github_cli_authenticated():
            gh_issue = create_github_precommit_issue(
                github_repo=gh_repo_target,
                commitment=precommit_for_issue,
                git_sha=judge_git_commit_sha,
                tsa_records=tsa_records,
                log_fn=state.log,
            )
            if precommit_strict and (
                gh_issue.get("created_at_unix") is None or float(gh_issue["created_at_unix"]) >= round_ts
            ):
                raise RuntimeError(
                    f"GitHub 封存 Issue #{gh_issue.get('issue_number')} 服务器时间未能早于 drand #{target_round} 开奖时刻，中止本轮抽题！"
                )
            (out_dir / "cnb-issue.json").write_text(json.dumps(gh_issue, ensure_ascii=False, indent=2), encoding="utf-8")
            public_anchor_recorded = True
            state.update(cnb_status=f"✅ 已在 GitHub 公示封存 Issue #{gh_issue['issue_number']} ({gh_issue['created_at']})")

        if args.cnb_token and not offline_precommit:
            repo_root = HERE.parent
            pre_sha = git_commit_and_push_cnb(
                repo_root=repo_root,
                paths_to_add=pre_files,
                commit_msg=f"chore(precommit): lock match precommit ({len(unique_ids)} items) before drand #{target_round}",
                cnb_repo=args.cnb_repo,
                cnb_token=args.cnb_token,
                log_fn=state.log,
            )
            cnb_issue = create_cnb_precommit_issue(
                cnb_repo=args.cnb_repo,
                cnb_token=args.cnb_token,
                commitment=precommit_for_issue,
                git_sha=pre_sha,
                tsa_records=tsa_records,
                log_fn=state.log,
            )
            if precommit_strict and (
                cnb_issue.get("created_at_unix") is None or float(cnb_issue["created_at_unix"]) >= round_ts
            ):
                raise RuntimeError(
                    f"CNB 封存 Issue #{cnb_issue.get('issue_number')} 服务器时间未能早于 drand #{target_round} 开奖时刻，中止本轮抽题！"
                )
            target_issue_file = (out_dir / "cnb-mirror-issue.json") if public_anchor_recorded else (out_dir / "cnb-issue.json")
            target_issue_file.write_text(json.dumps(cnb_issue, ensure_ascii=False, indent=2), encoding="utf-8")
            if not public_anchor_recorded:
                public_anchor_recorded = True
                state.update(cnb_status=f"✅ 已推 CNB 公开承诺 & 封存 Issue #{cnb_issue['issue_number']} ({cnb_issue['created_at']})")

        if getattr(args, "match_seq", None) is not None and not offline_precommit and not public_anchor_recorded:
            raise RuntimeError(
                "[开奖前公网承诺硬门禁阻断] 正式赛季场次必须在 drand 开奖前将加密承诺登记至公开 GitHub Issue（gh 登录）或 CNB 公开仓库（CNB_TOKEN），"
                "严禁静默退化为仅存本地硬盘！"
            )

        # 实时等待未来开奖时刻到来
        while True:
            rem = round_ts - time.time()
            state.update(countdown_sec=max(0.0, rem))
            if rem <= -1.2:
                break
            time.sleep(0.25)

        # ==================== 阶段 3：双节点拉取 drand 验签并全量排序 ====================
        state.update(stage=3)
        beacon = fetch_drand_dual_nodes(target_round, state)
        (out_dir / "beacon.json").write_text(json.dumps(beacon, ensure_ascii=False, indent=2), encoding="utf-8")

        seed = beacon["randomness"]
        ranked_ids = sorted(unique_ids, key=lambda pid: draw_sort_key(seed, pid))
        top_preview = [
            {"info_id": pid, "title": by_id[pid].get("title"), "area_name": by_id[pid].get("areaName")}
            for pid in ranked_ids[:10]
        ]
        state.update(beacon=beacon, top_preview=top_preview)
        state.log(f"已完成全部 {len(ranked_ids)} 条等概率确定性排序！前 5 顺位 ID：{ranked_ids[:5]}", "ok")
        time.sleep(4.0)  # 留出画面阅读双节点验签与排序结果

        # ==================== 阶段 4：严格按顺位逐条验件 ====================
        state.update(stage=4)
        inspected: list[dict[str, Any]] = []
        selected: list[dict[str, Any]] = []
        seen_purchasers: set[str] = set()
        seen_title_prefixes: set[str] = set()

        # 扫描历史所有已公证批次中签的 info_id，防止跨期公告更新时间变动导致重复考同一道题
        historical_selected_ids: set[int] = set()
        runs_root_dir = HERE.parent / "runs"
        if runs_root_dir.exists():
            for hist_dir in runs_root_dir.iterdir():
                if not hist_dir.is_dir() or hist_dir.resolve() == out_dir.resolve():
                    continue
                hist_rep = hist_dir / "selection-report.json"
                if hist_rep.exists():
                    try:
                        hdata = json.loads(hist_rep.read_text(encoding="utf-8"))
                        for hs in hdata.get("selected", []):
                            if hs.get("info_id") is not None:
                                historical_selected_ids.add(int(hs["info_id"]))
                    except Exception:
                        pass

        def _make_skip_inspection(reason_msg: str, fname: str = "无可用附件") -> dict[str, Any]:
            return {
                "inspected_file": fname,
                "file_ext": "",
                "page_count": 0,
                "unit_label": "页",
                "char_count": 0,
                "cn_char_count": 0,
                "preview_png_exists": False,
                "preview_page": 0,
                "category": "未知",
                "gates": {
                    "gate1_tender_body": False,
                    "gate2_tech_requirement": False,
                    "gate3_scoring_criteria": False,
                    "gate4_readable_unique": False,
                    "gate5_budget_floor": False,
                },
                "evidence": {},
                "package_assignment": None,
                "verdict": "跳过",
                "reason": reason_msg,
            }

        for rank, pid in enumerate(ranked_ids[: args.max_inspect], 1):
            if len(selected) >= args.target_selected:
                break
            it = by_id[pid]
            title = str(it.get("title") or "")
            area_name = str(it.get("areaName") or "")
            purchasing_unit = str(it.get("purchasingUnit") or "")

            state.update(
                current_item={
                    "rank": rank,
                    "info_id": pid,
                    "title": title,
                    "area_name": area_name,
                    "purchasing_unit": purchasing_unit,
                    "category": "识别中",
                    "inspected_file": "正在查询附件列表…",
                    "file_sha256": "",
                    "gates": {},
                    "reason": "正在调用 list_project_attachments 下载原文件并核验六条纸面硬门槛（本地前五项）…",
                    "verdict": "",
                    "preview_url": "",
                }
            )
            state.log(f"--- 顺位 #{rank} | ID={pid} | {title[:36]} ---", "info")

            att_records: list[dict[str, Any]] = []
            primary_sha = ""
            inspection: dict[str, Any]
            preview_url = ""

            if pid in historical_selected_ids:
                inspection = _make_skip_inspection(
                    f"未满足门槛4（千里马 ID {pid} 已在历史公证批次中签参评，防跨期重复抽题）"
                )
            else:
                atts: list[dict[str, Any]] = []
                att_fetch_err = ""
                for att_try in range(1, 4):
                    try:
                        att_sc = client.call("list_project_attachments", {"id": pid})
                        atts = list(att_sc.get("apiResponse", {}).get("data") or [])
                        att_fetch_err = ""
                        break
                    except Exception as exc_att:
                        att_fetch_err = str(exc_att)[:120]
                        state.log(f"[重试] 查询 ID={pid} 附件列表失败（第 {att_try}/3 次）：{att_fetch_err}", "warn")
                        time.sleep(1.5 * att_try)

                primary_att = pick_primary_attachment(atts) if not att_fetch_err else None

                if att_fetch_err:
                    inspection = _make_skip_inspection(f"未满足门槛1（附件查询接口连续重试失败：{att_fetch_err}）")
                elif not primary_att or not primary_att.get("fileUrl"):
                    inspection = _make_skip_inspection("未满足门槛1（附件接口返回为空或无可下载链接）")
                else:
                    safe_name = sanitize_filename(primary_att["fileName"])
                    local_path = att_dir / f"{rank:02d}_{pid}_{safe_name}"
                    state.log(f">>> 下载主附件：{primary_att['fileName']} ({primary_att.get('fileSize')} KB)", "req")
                    t_dl = time.monotonic()
                    file_bytes: bytes | None = None
                    dl_err = ""
                    for dl_try in range(1, 3):
                        try:
                            dl_req = urllib.request.Request(primary_att["fileUrl"], headers={"User-Agent": "Mozilla/5.0"})
                            with urllib.request.urlopen(dl_req, timeout=45) as resp:
                                file_bytes = resp.read()
                            if not file_bytes:
                                raise RuntimeError("远端返回 0 字节空文件")
                            dl_err = ""
                            break
                        except Exception as exc_dl:
                            dl_err = str(exc_dl)[:140]
                            state.log(f"[WARN] 下载主附件失败（第 {dl_try}/2 次）：{dl_err}", "warn")
                            time.sleep(1.5 * dl_try)

                    if dl_err or not file_bytes:
                        for a in atts:
                            att_records.append(
                                {
                                    "filepath_id": a.get("filepathId"),
                                    "file_name": a.get("fileName"),
                                    "file_size_kb": a.get("fileSize"),
                                    "downloaded": False,
                                    "local_relpath": None,
                                    "sha256": None,
                                }
                            )
                        inspection = _make_skip_inspection(
                            f"未满足门槛1（原附件外链下载失败/超时，无法获取原文：{dl_err}）",
                            fname=str(primary_att.get("fileName") or "下载失败"),
                        )
                    else:
                        local_path.write_bytes(file_bytes)
                        primary_sha = sha256_bytes(file_bytes)
                        state.log(f"<<< 下载完成 {len(file_bytes)//1024} KB ({time.monotonic()-t_dl:.2f}s) | SHA256={primary_sha[:18]}...", "hash")

                        for a in atts:
                            rec = {
                                "filepath_id": a.get("filepathId"),
                                "file_name": a.get("fileName"),
                                "file_size_kb": a.get("fileSize"),
                                "downloaded": a is primary_att,
                                "local_relpath": f"attachments/{local_path.name}" if a is primary_att else None,
                                "sha256": primary_sha if a is primary_att else None,
                            }
                            att_records.append(rec)

                        preview_png = preview_dir / f"rank_{rank:02d}_{pid}.png"
                        inspection = inspect_tender_document(
                            file_path=local_path,
                            title=title,
                            purchasing_unit=purchasing_unit,
                            seen_purchasers=seen_purchasers,
                            seen_title_prefixes=seen_title_prefixes,
                            randomness=seed,
                            info_id=pid,
                            preview_png=preview_png,
                        )
                        if inspection["preview_png_exists"]:
                            preview_url = f"/previews/{preview_png.name}"

            verdict = inspection["verdict"]
            reason = inspection["reason"]

            # 一旦该顺位本地五门禁入选，必须全量下载并锁定该项目所有可下载附件（含澄清/附表/清单）的 SHA-256 指纹
            if verdict == "入选" and att_records:
                for att_idx, (a_meta, rec_meta) in enumerate(zip(atts, att_records), 1):
                    if rec_meta["downloaded"] or not a_meta.get("fileUrl"):
                        continue
                    aux_safe = sanitize_filename(str(a_meta.get("fileName") or f"att_{att_idx}"))
                    aux_local = att_dir / f"{rank:02d}_{pid}_att{att_idx:02d}_{aux_safe}"
                    try:
                        state.log(f">>> 下载入选项目附属附件 #{att_idx}: {a_meta.get('fileName')}", "req")
                        aux_req = urllib.request.Request(a_meta["fileUrl"], headers={"User-Agent": "Mozilla/5.0"})
                        with urllib.request.urlopen(aux_req, timeout=45) as aux_resp:
                            aux_bytes = aux_resp.read()
                        if aux_bytes:
                            aux_local.write_bytes(aux_bytes)
                            aux_sha = sha256_bytes(aux_bytes)
                            rec_meta["downloaded"] = True
                            rec_meta["local_relpath"] = f"attachments/{aux_local.name}"
                            rec_meta["sha256"] = aux_sha
                            state.log(f"<<< 附属附件 #{att_idx} 已锁定 SHA256={aux_sha[:18]}...", "hash")
                    except Exception as exc_aux:
                        state.log(f"[WARN] 附属附件 #{att_idx} 下载异常：{str(exc_aux)[:120]}", "warn")

            # v2.0 晚揭题防白烧钱门禁：在向 5 家软件付费点生成前，于本地无头沙盒前置核验「门槛 6：可评纯技术满分 >= 30 分」
            local_g6_mode = str(getattr(args, "local_gate6", "require") or "require")
            if verdict == "入选" and local_g6_mode != "skip":
                dl_paths = [
                    out_dir / str(r["local_relpath"])
                    for r in att_records
                    if r.get("downloaded") and r.get("local_relpath") and (out_dir / str(r["local_relpath"])).is_file()
                ]
                g6_ok, g6_score, g6_note = run_local_gate6_precheck(
                    dl_paths,
                    info_id=pid,
                    title=title,
                    purchasing_unit=purchasing_unit,
                    min_tech_max=float(getattr(args, "min_tech_max", 30.0)),
                    model=str(getattr(args, "gate6_model", "gpt-6.2-astra")),
                    effort=str(getattr(args, "gate6_effort", "max")),
                    strict=(local_g6_mode == "require"),
                    log_fn=state.log,
                )
                if g6_ok is False:
                    inspection.setdefault("gates", {})["gate6_scorable_tech_floor"] = False
                    if g6_score is not None:
                        inspection["prechecked_scorable_tech_max_score"] = g6_score
                    verdict = "跳过"
                    reason = f"未满足门槛6（开写前前置双盲提表核验可评纯技术满分不足 30 分：{g6_note}）"
                    inspection["verdict"] = verdict
                    inspection["reason"] = reason
                elif g6_ok is True:
                    inspection.setdefault("gates", {})["gate6_scorable_tech_floor"] = True
                    if g6_score is not None:
                        inspection["prechecked_scorable_tech_max_score"] = g6_score
                    reason = f"{reason.rstrip('。')}；{g6_note}。"
                    inspection["reason"] = reason

            if verdict == "入选":
                norm_unit = re.sub(r"\s+", "", purchasing_unit)
                norm_prefix = re.sub(r"[（(【\[].*?[）)】\]]", "", title)[:14]
                if norm_unit:
                    seen_purchasers.add(norm_unit)
                if len(norm_prefix) >= 8:
                    seen_title_prefixes.add(norm_prefix)

            record = {
                "rank": rank,
                "info_id": pid,
                "title": title,
                "area_name": area_name,
                "purchasing_unit": purchasing_unit,
                "publish_time": it.get("publishTime") or "",
                "budget_amount": it.get("budgetAmount"),
                "category": inspection["category"],
                "inspected_file": inspection["inspected_file"],
                "primary_file_sha256": primary_sha,
                "page_count": inspection["page_count"],
                "unit_label": inspection["unit_label"],
                "char_count": inspection["char_count"],
                "gates": inspection["gates"],
                "evidence": inspection["evidence"],
                "package_assignment": inspection["package_assignment"],
                "attachments": att_records,
                "verdict": verdict,
                "reason": reason,
                "checked_at_cst": fmt_cst(ms=True),
            }
            inspected.append(record)
            if verdict == "入选":
                selected.append(record)

            ev = inspection["evidence"]
            state.update(
                selected_count=len(selected),
                inspected_count=len(inspected),
                selected=selected,
                current_item={
                    "rank": rank,
                    "info_id": pid,
                    "title": title,
                    "area_name": area_name,
                    "purchasing_unit": purchasing_unit,
                    "category": inspection["category"],
                    "inspected_file": inspection["inspected_file"],
                    "file_sha256": primary_sha,
                    "file_meta": f"{inspection['page_count']} {inspection['unit_label']} · 约 {inspection['char_count']:,} 字",
                    "gates": inspection["gates"],
                    "score_excerpt": f"[{ev.get('score_location', '')}] {ev.get('score_snippet', '')}",
                    "points_excerpt": f"[{ev.get('points_location', '')}] {ev.get('points_snippet', '')}",
                    "reason": reason,
                    "verdict": verdict,
                    "selected_no": len(selected),
                    "preview_url": preview_url,
                    "preview_page": inspection["preview_page"],
                },
            )
            state.log(
                f"判定结果：顺位 #{rank} ID={pid} -> 【{verdict}】（当前已选 {len(selected)}/{args.target_selected}）",
                "ok" if verdict == "入选" else "warn",
            )
            time.sleep(4.2)  # 留出画面展示 PDF 评分页/原文与四门禁结果

        # ==================== 阶段 5：落盘复核包并联网自检 ====================
        state.update(stage=5, selected=selected, inspected_count=len(inspected), selected_count=len(selected))
        report = {
            "protocol_version": PROTOCOL_VERSION,
            "target_date": args.date,
            "drand_round": target_round,
            "drand_randomness": seed,
            "pool_count": len(unique_ids),
            "pool_sha256": pool_sha,
            "target_selected": args.target_selected,
            "max_inspect": args.max_inspect,
            "inspected_count": len(inspected),
            "selected_count": len(selected),
            "completed_at_cst": fmt_cst(ms=True),
            "inspected": inspected,
            "selected": selected,
        }
        (out_dir / "selection-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        write_markdown_reports(out_dir, commitment, beacon, report)
        state.log("已写入 selection-report.json、逐次查验.md、每日摘要.md", "ok")

        # 实时运行独立复算脚本 recheck.py --online --require-all-attachments（本机刚下载完附件强制 100% 实件核验）
        state.log(">>> 正在执行独立复核：python3 recheck.py --online --require-all-attachments", "req")
        rc_proc = subprocess.run(
            [sys.executable, str(recheck_dst), "--online", "--require-all-attachments", "--dir", str(out_dir)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        for line in rc_proc.stdout.splitlines():
            if line.strip():
                state.log(line.strip(), "ok" if "[PASS]" in line else "info")
        if rc_proc.returncode != 0:
            raise RuntimeError(f"独立复算自检未通过：{rc_proc.stderr}")
        state.update(recheck_passed=True)
        state.log("全部抽题、存档与联网双节点独立复算均已通过 ✅", "ok")
        time.sleep(5.0)
        state.update(done=True)
    except Exception as exc:
        state.log(f"[ERROR] {exc}", "warn")
        state.update(error=str(exc), done=True)


def record_live_console_loop(url: str, out_mp4: Path, state: LiveState, worker: threading.Thread, fps: int = 4) -> None:
    """在真实抽题运行期间，1:1 原速同步抓取 Chrome 实时审计台画面并直接编码为 H.264 MP4。"""
    from playwright.sync_api import sync_playwright

    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    ff_cmd = [
        FFMPEG,
        "-y",
        "-v",
        "error",
        "-f",
        "image2pipe",
        "-vcodec",
        "png",
        "-framerate",
        str(fps),
        "-i",
        "-",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-r",
        "24",
        "-movflags",
        "+faststart",
        str(out_mp4),
    ]
    ff = subprocess.Popen(ff_cmd, stdin=subprocess.PIPE)
    assert ff.stdin is not None

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 720})
        page.goto(url, wait_until="load")
        t_start = time.monotonic()
        frames_written = 0
        interval = 1.0 / fps

        try:
            while True:
                png = page.screenshot(type="png")
                elapsed = time.monotonic() - t_start
                target_frames = max(frames_written + 1, int(elapsed * fps) + 1)
                repeats = min(target_frames - frames_written, fps * 2)
                for _ in range(repeats):
                    ff.stdin.write(png)
                    frames_written += 1

                if not worker.is_alive() and state.snapshot().get("done"):
                    # 尾帧补齐 1 秒便于定格阅读
                    for _ in range(fps):
                        ff.stdin.write(png)
                        frames_written += 1
                    break

                next_t = t_start + frames_written * interval
                sleep_s = next_t - time.monotonic()
                if sleep_s > 0.01:
                    time.sleep(sleep_s)
        finally:
            ff.stdin.close()
            ff.wait(timeout=30)
            browser.close()


def run_local_gate6_precheck(
    downloaded_files: list[Path],
    *,
    info_id: int,
    title: str,
    purchasing_unit: str,
    min_tech_max: float = 30.0,
    model: str = "gpt-6.2-astra",
    effort: str = "max",
    strict: bool = True,
    log_fn: Any = print,
) -> tuple[bool | None, float | None, str]:
    """在向 5 家软件点击付费生成前，在本地隔离沙盒调用双盲 Stage 1 预核门槛 6（可评纯技术满分 >= 30 分）。
    安全保护：强制使用本机日常 `~/.codex` 会话，严禁触碰云端专用 `~/.bidbench_codex_sub` 以免消费云端一次性 refresh_token。
    """
    import tempfile as _tempfile

    repo_root = HERE.parent
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    try:
        from scoring.agent_judge.orchestrator import detect_codex_auth_channel, resolve_codex_bin, run_pipeline as _run_judge_stage1
    except Exception as exc_imp:
        if strict:
            raise RuntimeError(f"无法加载本地门槛 6 预检引擎：{exc_imp}") from exc_imp
        log_fn(f"[WARN] 跳过本地门槛 6 预检（模块未就绪：{exc_imp}）", "warn")
        return None, None, ""

    dedicated_cloud_home = (Path.home() / ".bidbench_codex_sub").resolve()
    default_local_auth = Path.home() / ".codex" / "auth.json"
    init_local_auth_sha = (
        sha256_bytes(default_local_auth.read_bytes())
        if (not dedicated_cloud_home.exists() and default_local_auth.is_file())
        else ""
    )
    prev_codex_home = os.environ.get("CODEX_HOME")
    if prev_codex_home and Path(prev_codex_home).expanduser().resolve() == dedicated_cloud_home:
        os.environ.pop("CODEX_HOME", None)

    def _maybe_sync_rotated_local_auth_to_github() -> None:
        if not init_local_auth_sha or not default_local_auth.is_file():
            return
        cur_raw = default_local_auth.read_bytes()
        if sha256_bytes(cur_raw) == init_local_auth_sha:
            return
        gh_repo_sync = os.environ.get("BIDBENCH_GITHUB_REPO", "wangxiaoshao1998-hue/bidbench").strip()
        if not gh_repo_sync:
            return
        import base64 as _b64

        env_gh = dict(os.environ)
        env_gh["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + env_gh.get("PATH", "")
        b64_s = _b64.b64encode(cur_raw).decode("ascii")
        sp = subprocess.run(
            ["gh", "secret", "set", "CODEX_AUTH_JSON_B64", "--repo", gh_repo_sync],
            input=b64_s,
            text=True,
            env=env_gh,
            capture_output=True,
            timeout=30,
        )
        if sp.returncode == 0:
            log_fn(f"<<< [云端令牌同步] 本地 Codex 令牌已刷新，已自动同步最新 CODEX_AUTH_JSON_B64 至 {gh_repo_sync} ✅", "ok")
        else:
            err_msg = (sp.stderr or sp.stdout or "").strip()[:240]
            log_fn(
                f"<<< [云端令牌同步失败 · 高危告警] 本地 Codex 令牌已刷新但写入 {gh_repo_sync} Secret 失败 (rc={sp.returncode}): {err_msg}；"
                "请立即手动同步最新 auth.json 至 CODEX_AUTH_JSON_B64 防止云端单次 refresh_token 失效！",
                "warn",
            )

    try:
        try:
            c_bin = resolve_codex_bin()
            ch = detect_codex_auth_channel(c_bin)
            if ch == "unknown":
                raise RuntimeError("本机日常 Codex CLI 未登录")
        except Exception as exc_bin:
            if strict:
                raise RuntimeError(
                    f"本地前置门槛 6 预检需要可用的本机 Codex 会话（或显式传 --local-gate6 skip）：{exc_bin}"
                ) from exc_bin
            log_fn(f"[WARN] 本机 Codex 未就绪，门槛 6 延后至云端锁表阶段核验：{exc_bin}", "warn")
            return None, None, ""

        log_fn(f">>> [防白烧钱前置预检] 正在本地双盲核验 ID={info_id} 门槛 6（可评纯技术满分 >= {min_tech_max:g} 分）…", "req")
        with _tempfile.TemporaryDirectory(prefix=f"bb_gate6_pre_{info_id}_") as td:
            td_p = Path(td)
            c_dir = td_p / "case"
            inp_dir = c_dir / "input"
            inp_dir.mkdir(parents=True, exist_ok=True)
            for idx_f, fp in enumerate(downloaded_files, 1):
                shutil.copy2(fp, inp_dir / f"{idx_f:02d}_{fp.name}")
            (c_dir / "case-config.json").write_text(
                json.dumps(
                    {
                        "case_id": f"GATE6-PRE-{info_id}",
                        "project_title": title,
                        "purchasing_unit": purchasing_unit,
                        "qianlima_info_id": info_id,
                        "season_track": "pilot_calibration_v0",
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            out_d = td_p / "out"
            try:
                res = _run_judge_stage1(
                    case_dir=c_dir,
                    out_dir=out_d,
                    model=model,
                    reasoning_effort=effort,
                    lock_rubric_only=True,
                    min_tech_max_gate=min_tech_max,
                    resume=False,
                )
                sc_max = float(res["scorable_technical_max_score"])
                msg = f"门槛6前置双盲核验通过（可评纯技术满分 {sc_max:g} 分 ≥ {min_tech_max:g} 分）"
                log_fn(f"<<< {msg} ✅", "ok")
                return True, sc_max, msg
            except RuntimeError as r_err:
                err_s = str(r_err)
                if "[抽题门槛 6 拦截]" in err_s or "[抽题验件熔断" in err_s:
                    m_sc = re.search(r"满分\s*\(([0-9]+(?:\.[0-9]+)?)\)", err_s)
                    det_sc = float(m_sc.group(1)) if m_sc else None
                    log_fn(f"<<< [门槛6未过 · 零成本顺位跳过] {err_s}", "warn")
                    return False, det_sc, err_s
                raise
    finally:
        try:
            _maybe_sync_rotated_local_auth_to_github()
        except Exception as exc_sync:
            log_fn(f"[WARN] 本地 Codex 刷新令牌同步检查异常：{exc_sync}", "warn")


def resolve_public_judge_commit_sha(
    *,
    github_repo: str = "wangxiaoshao1998-hue/bidbench",
    explicit_sha: str | None = None,
    branch: str = "main",
) -> str:
    """获取开奖前公开承诺应绑定的公开评标仓库 Commit SHA（杜绝写入本地脏工作树私有 Commit）。"""
    if explicit_sha:
        clean = explicit_sha.strip()
        if not re.fullmatch(r"[0-9a-fA-F]{40}", clean):
            raise ValueError(f"--judge-commit-sha 必须为 40 位完整 Git Commit SHA，当前为: {clean!r}")
        return clean.lower()

    gh_repo = (github_repo or "").strip()
    if gh_repo:
        remote_url = f"https://github.com/{gh_repo}.git"
        res = subprocess.run(
            ["git", "ls-remote", remote_url, f"refs/heads/{branch}"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if res.returncode == 0 and res.stdout.strip():
            sha = res.stdout.strip().split()[0]
            if re.fullmatch(r"[0-9a-fA-F]{40}", sha):
                return sha.lower()
        raise RuntimeError(
            f"[公开评委版本锚定失败] 无法从公开仓库 {remote_url} 读取 refs/heads/{branch} 的最新 Commit SHA "
            f"(rc={res.returncode}, err={res.stderr.strip()})；禁止回退写入未同步的本地脏仓库 Commit！"
            "如离线演练请显式传入 --judge-commit-sha <40位公开Commit>。"
        )
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=HERE.parent, text=True).strip()


def preflight_local_gate6_codex_auth(*, model: str, strict: bool) -> None:
    """在发布 CNB 开奖前承诺 Issue 之前预检本机 Codex 订阅连通性（防止单次 OAuth 令牌失效导致开奖后中途流产）。"""
    repo_root = HERE.parent
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    try:
        from scoring.agent_judge.orchestrator import resolve_codex_bin, run_codex_preflight
    except Exception as exc_imp:
        if strict:
            raise RuntimeError(f"无法加载本机门槛 6 预检依赖：{exc_imp}") from exc_imp
        return

    dedicated_cloud_home = (Path.home() / ".bidbench_codex_sub").resolve()
    default_local_auth = Path.home() / ".codex" / "auth.json"
    init_sha = (
        sha256_bytes(default_local_auth.read_bytes())
        if (not dedicated_cloud_home.exists() and default_local_auth.is_file())
        else ""
    )
    prev_ch = os.environ.get("CODEX_HOME")
    if prev_ch and Path(prev_ch).expanduser().resolve() == dedicated_cloud_home:
        os.environ.pop("CODEX_HOME", None)
    try:
        c_bin = resolve_codex_bin()
        run_codex_preflight(c_bin, model)
        print(f"[PRE-COMMIT CODEX PREFLIGHT PASSED] 本机门槛 6 预检模型 {model} 认证与沙盒连通正常 ✅", flush=True)
        if init_sha and default_local_auth.is_file():
            cur_raw = default_local_auth.read_bytes()
            if sha256_bytes(cur_raw) != init_sha:
                import base64 as _b64

                gh_repo_sync = os.environ.get("BIDBENCH_GITHUB_REPO", "wangxiaoshao1998-hue/bidbench").strip()
                if gh_repo_sync:
                    env_gh = dict(os.environ)
                    env_gh["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + env_gh.get("PATH", "")
                    sp = subprocess.run(
                        ["gh", "secret", "set", "CODEX_AUTH_JSON_B64", "--repo", gh_repo_sync],
                        input=_b64.b64encode(cur_raw).decode("ascii"),
                        text=True,
                        env=env_gh,
                        capture_output=True,
                        timeout=30,
                    )
                    if sp.returncode != 0:
                        raise RuntimeError(
                            f"本机 Codex 令牌已在开奖前预检时刷新，但同步至 {gh_repo_sync} Secret 失败: {(sp.stderr or sp.stdout).strip()}"
                        )
                    print(f"[PRE-COMMIT CODEX SYNC] 已同步刷新后的 CODEX_AUTH_JSON_B64 至 {gh_repo_sync} ✅", flush=True)
    except Exception as exc_pf:
        if strict:
            raise RuntimeError(
                f"[开奖前阻断 · 本机 Codex 认证预检未通过] {exc_pf}（请先执行 `codex login` 刷新登录态并同步至 GitHub Secret，"
                "或传 --local-gate6 skip 跳过本地预检；已阻止在鉴权异常状态下发布公证承诺！）"
            ) from exc_pf
        print(f"[WARN] 本机 Codex 预检未通过（auto 模式将延后至云端核验门槛 6）：{exc_pf}", flush=True)
    finally:
        if prev_ch is not None:
            os.environ["CODEX_HOME"] = prev_ch


def is_github_cli_authenticated() -> bool:
    env_gh = dict(os.environ)
    env_gh["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + env_gh.get("PATH", "")
    try:
        r = subprocess.run(["gh", "auth", "status"], env=env_gh, capture_output=True, text=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False


def assert_official_precommit_channel_ready(
    *,
    match_seq: int | None,
    github_repo: str,
    cnb_token: str,
    allow_offline_precommit: bool = False,
    gh_authed_fn: Any = None,
) -> None:
    """正式赛开抽前硬门禁：若指定了正式场次号 (--match-seq >= 1)，开拉候选池前必须已具备至少一条可用的公网承诺发布通道（GitHub gh 登录或 CNB_TOKEN）。"""
    if match_seq is None or allow_offline_precommit:
        return
    if int(match_seq) < 1:
        raise ValueError(f"--match-seq 必须为 >= 1 的正整数，当前为 {match_seq}")
    chk_gh = gh_authed_fn if gh_authed_fn is not None else is_github_cli_authenticated
    has_gh = bool((github_repo or "").strip()) and bool(chk_gh())
    has_cnb = bool((cnb_token or "").strip())
    if not has_gh and not has_cnb:
        raise RuntimeError(
            f"[正式赛开奖前公网承诺门禁阻断] 场次 #{int(match_seq):03d} 既未检测到已登录的 GitHub CLI (`gh auth login`)，"
            "也未配置环境变量 `CNB_TOKEN`；严禁在无公网预先承诺通道的情况下仅凭本地硬盘开抽！"
        )


def default_yesterday_cst() -> str:
    return (now_cst() - timedelta(days=1)).strftime("%Y-%m-%d")


def _resolve_sliding_dates(runs_root: Path, start_date_opt: str | None, end_date_str: str, auto_sliding: bool) -> list[str]:
    from datetime import date as _date

    end_d = _date.fromisoformat(end_date_str)
    if start_date_opt:
        start_d = _date.fromisoformat(start_date_opt)
    elif auto_sliding and runs_root.exists():
        last_covered: _date | None = None
        for rdir in sorted(runs_root.iterdir()):
            cp = rdir / "commitment.json"
            bp = rdir / "beacon.json"
            if rdir.is_dir() and cp.exists() and bp.exists():
                cdata = json.loads(cp.read_text(encoding="utf-8"))
                cdates = cdata.get("covered_dates") or [cdata.get("target_date")]
                for ds in cdates:
                    if ds and re.match(r"^\d{4}-\d{2}-\d{2}$", str(ds)):
                        d_obj = _date.fromisoformat(str(ds))
                        if last_covered is None or d_obj > last_covered:
                            last_covered = d_obj
        start_d = (last_covered + timedelta(days=1)) if last_covered else end_d
    else:
        start_d = end_d

    if start_d > end_d:
        raise RuntimeError(
            f"滑动抽题池起点 ({start_d.isoformat()}) 晚于昨日终点 ({end_d.isoformat()})：最新标讯池已被前序批次覆盖，请勿同日重复开抽！"
        )
    days: list[str] = []
    cur = start_d
    while cur <= end_d:
        days.append(cur.isoformat())
        cur += timedelta(days=1)
    return days


def resume_after_gate6_skip(
    *,
    out_dir: Path,
    api_key: str,
    gate6_skip_reason: str,
    skip_info_id: int | None = None,
    cnb_repo: str = DEFAULT_CNB_REPO,
    cnb_token: str = "",
    local_gate6: str = "require",
    min_tech_max: float = 30.0,
    gate6_model: str = "gpt-6.2-astra",
    gate6_effort: str = "max",
    reveal_immediately: bool = False,
) -> None:
    """当已入选项目在云端开写前双盲锁表（lock-rubric.yml）中未通过门槛 6（可评纯技术满分 < 30 分）时，
    基于原封存 commitment.json / pool.csv / beacon.json 严格从下一顺位继续验件，零重摇号、零跳号。"""
    commitment = json.loads((out_dir / "commitment.json").read_text(encoding="utf-8"))
    beacon = json.loads((out_dir / "beacon.json").read_text(encoding="utf-8"))
    report = json.loads((out_dir / "selection-report.json").read_text(encoding="utf-8"))
    pool_path = out_dir / "pool.csv"

    by_id: dict[int, dict[str, Any]] = {}
    with pool_path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            pid = int(row["info_id"])
            by_id[pid] = {
                "id": pid,
                "title": row["title"],
                "purchasingUnit": row["purchasing_unit"],
                "areaName": row["area_name"],
                "publishTime": row["publish_time"],
                "budgetAmount": row["budget_amount"],
                "infoType": row["info_type"],
            }
    seed = beacon["randomness"]
    ranked_ids = sorted(by_id.keys(), key=lambda pid: draw_sort_key(seed, pid))

    inspected: list[dict[str, Any]] = list(report["inspected"])
    prev_winner: dict[str, Any] | None = None
    if skip_info_id is not None:
        for rec_i in reversed(inspected):
            if int(rec_i.get("info_id", -1)) == int(skip_info_id) and rec_i.get("verdict") == "入选":
                prev_winner = rec_i
                break
        if prev_winner is None:
            raise RuntimeError(f"未在当前 selection-report.json 的『入选』记录中找到 info_id={skip_info_id}！")
    else:
        if not inspected or inspected[-1].get("verdict") != "入选":
            raise RuntimeError("当前 selection-report.json 末尾记录并非待锁表的『入选』条目（如为多题模式请显式传 --skip-info-id）！")
        prev_winner = inspected[-1]
    prev_winner["verdict"] = "跳过"
    prev_winner.setdefault("gates", {})["gate6_scorable_tech_floor"] = False
    prev_winner["reason"] = f"未满足门槛6（云端开写前双盲锁表核验可评纯技术满分不足 30 分：{gate6_skip_reason}）"
    prev_winner["gate6_skipped_at_cst"] = fmt_cst(ms=True)

    state = LiveState(target_date=commitment["target_date"], target_selected=int(commitment["target_selected"]))
    client = QianlimaMCPClient(api_key, state)
    ensure_pdf_helper()
    att_dir = out_dir / "attachments"
    preview_dir = out_dir / "previews"
    att_dir.mkdir(exist_ok=True)
    preview_dir.mkdir(exist_ok=True)

    selected: list[dict[str, Any]] = [r for r in inspected if r.get("verdict") == "入选"]
    seen_purchasers: set[str] = set()
    seen_title_prefixes: set[str] = set()
    for r in selected:
        nu = re.sub(r"\s+", "", str(r.get("purchasing_unit") or ""))
        np = re.sub(r"[（(【\[].*?[）)】\]]", "", str(r.get("title") or ""))[:14]
        if nu:
            seen_purchasers.add(nu)
        if len(np) >= 8:
            seen_title_prefixes.add(np)

    historical_selected_ids: set[int] = set()
    runs_root_dir = HERE.parent / "runs"
    if runs_root_dir.exists():
        for hist_dir in runs_root_dir.iterdir():
            if not hist_dir.is_dir() or hist_dir.resolve() == out_dir.resolve():
                continue
            hist_rep = hist_dir / "selection-report.json"
            if hist_rep.exists():
                try:
                    hdata = json.loads(hist_rep.read_text(encoding="utf-8"))
                    for hs in hdata.get("selected", []):
                        if hs.get("info_id") is not None:
                            historical_selected_ids.add(int(hs["info_id"]))
                except Exception:
                    pass

    start_rank = len(inspected) + 1
    max_inspect = int(commitment.get("max_inspect", MAX_INSPECT))
    target_selected = int(commitment.get("target_selected", TARGET_SELECTED))

    for rank in range(start_rank, min(max_inspect, len(ranked_ids)) + 1):
        if len(selected) >= target_selected:
            break
        pid = ranked_ids[rank - 1]
        it = by_id[pid]
        title = str(it.get("title") or "")
        area_name = str(it.get("areaName") or "")
        purchasing_unit = str(it.get("purchasingUnit") or "")
        state.log(f"--- [门槛6递补] 顺位 #{rank} | ID={pid} | {title[:36]} ---", "info")

        att_records: list[dict[str, Any]] = []
        atts: list[dict[str, Any]] = []
        primary_sha = ""
        if pid in historical_selected_ids:
            inspection = {
                "inspected_file": "无可用附件",
                "page_count": 0,
                "unit_label": "页",
                "char_count": 0,
                "category": "未知",
                "gates": {
                    "gate1_tender_body": False,
                    "gate2_tech_requirement": False,
                    "gate3_scoring_criteria": False,
                    "gate4_readable_unique": False,
                    "gate5_budget_floor": False,
                },
                "evidence": {},
                "package_assignment": None,
                "verdict": "跳过",
                "reason": f"未满足门槛4（千里马 ID {pid} 已在历史公证批次中签参评）",
            }
        else:
            atts = []
            att_fetch_err = ""
            for att_try in range(1, 4):
                try:
                    att_sc = client.call("list_project_attachments", {"id": pid})
                    atts = list(att_sc.get("apiResponse", {}).get("data") or [])
                    att_fetch_err = ""
                    break
                except Exception as exc_att:
                    att_fetch_err = str(exc_att)[:120]
                    state.log(f"[重试] [门槛6递补] 查询 ID={pid} 附件列表失败（第 {att_try}/3 次）：{att_fetch_err}", "warn")
                    time.sleep(1.5 * att_try)

            primary_att = pick_primary_attachment(atts) if not att_fetch_err else None
            if att_fetch_err:
                inspection = {
                    "inspected_file": "无可用附件",
                    "page_count": 0,
                    "unit_label": "页",
                    "char_count": 0,
                    "category": "未知",
                    "gates": {
                        "gate1_tender_body": False,
                        "gate2_tech_requirement": False,
                        "gate3_scoring_criteria": False,
                        "gate4_readable_unique": False,
                        "gate5_budget_floor": False,
                    },
                    "evidence": {},
                    "package_assignment": None,
                    "verdict": "跳过",
                    "reason": f"未满足门槛1（附件查询接口连续重试失败：{att_fetch_err}）",
                }
            elif not primary_att or not primary_att.get("fileUrl"):
                inspection = {
                    "inspected_file": "无可用附件",
                    "page_count": 0,
                    "unit_label": "页",
                    "char_count": 0,
                    "category": "未知",
                    "gates": {
                        "gate1_tender_body": False,
                        "gate2_tech_requirement": False,
                        "gate3_scoring_criteria": False,
                        "gate4_readable_unique": False,
                        "gate5_budget_floor": False,
                    },
                    "evidence": {},
                    "package_assignment": None,
                    "verdict": "跳过",
                    "reason": "未满足门槛1（附件接口返回为空或无可下载链接）",
                }
            else:
                safe_name = sanitize_filename(primary_att["fileName"])
                local_path = att_dir / f"{rank:02d}_{pid}_{safe_name}"
                file_bytes: bytes | None = None
                dl_err = ""
                for dl_try in range(1, 3):
                    try:
                        dl_req = urllib.request.Request(primary_att["fileUrl"], headers={"User-Agent": "Mozilla/5.0"})
                        with urllib.request.urlopen(dl_req, timeout=45) as resp:
                            file_bytes = resp.read()
                        if not file_bytes:
                            raise RuntimeError("远端返回 0 字节空文件")
                        dl_err = ""
                        break
                    except Exception as exc_dl:
                        dl_err = str(exc_dl)[:140]
                        state.log(f"[WARN] [门槛6递补] 下载主附件失败（第 {dl_try}/2 次）：{dl_err}", "warn")
                        time.sleep(1.5 * dl_try)

                if dl_err or not file_bytes:
                    for a in atts:
                        att_records.append(
                            {
                                "filepath_id": a.get("filepathId"),
                                "file_name": a.get("fileName"),
                                "file_size_kb": a.get("fileSize"),
                                "downloaded": False,
                                "local_relpath": None,
                                "sha256": None,
                            }
                        )
                    inspection = {
                        "inspected_file": str(primary_att.get("fileName") or "下载失败"),
                        "page_count": 0,
                        "unit_label": "页",
                        "char_count": 0,
                        "category": "未知",
                        "gates": {
                            "gate1_tender_body": False,
                            "gate2_tech_requirement": False,
                            "gate3_scoring_criteria": False,
                            "gate4_readable_unique": False,
                            "gate5_budget_floor": False,
                        },
                        "evidence": {},
                        "package_assignment": None,
                        "verdict": "跳过",
                        "reason": f"未满足门槛1（原附件外链下载失败/超时，无法获取原文：{dl_err}）",
                    }
                else:
                    local_path.write_bytes(file_bytes)
                    primary_sha = sha256_bytes(file_bytes)
                    for a in atts:
                        att_records.append(
                            {
                                "filepath_id": a.get("filepathId"),
                                "file_name": a.get("fileName"),
                                "file_size_kb": a.get("fileSize"),
                                "downloaded": a is primary_att,
                                "local_relpath": f"attachments/{local_path.name}" if a is primary_att else None,
                                "sha256": primary_sha if a is primary_att else None,
                            }
                        )
                    preview_png = preview_dir / f"rank_{rank:02d}_{pid}.png"
                    inspection = inspect_tender_document(
                        file_path=local_path,
                        title=title,
                        purchasing_unit=purchasing_unit,
                        seen_purchasers=seen_purchasers,
                        seen_title_prefixes=seen_title_prefixes,
                        randomness=seed,
                        info_id=pid,
                        preview_png=preview_png,
                    )

        verdict = inspection["verdict"]
        reason = inspection["reason"]
        if verdict == "入选":
            nu = re.sub(r"\s+", "", purchasing_unit)
            np = re.sub(r"[（(【\[].*?[）)】\]]", "", title)[:14]
            if nu:
                seen_purchasers.add(nu)
            if len(np) >= 8:
                seen_title_prefixes.add(np)
        if verdict == "入选" and att_records:
            for att_idx, (a_meta, rec_meta) in enumerate(zip(atts, att_records), 1):
                if rec_meta["downloaded"] or not a_meta.get("fileUrl"):
                    continue
                aux_safe = sanitize_filename(str(a_meta.get("fileName") or f"att_{att_idx}"))
                aux_local = att_dir / f"{rank:02d}_{pid}_att{att_idx:02d}_{aux_safe}"
                try:
                    aux_req = urllib.request.Request(a_meta["fileUrl"], headers={"User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(aux_req, timeout=45) as aux_resp:
                        aux_bytes = aux_resp.read()
                    if aux_bytes:
                        aux_local.write_bytes(aux_bytes)
                        rec_meta["downloaded"] = True
                        rec_meta["local_relpath"] = f"attachments/{aux_local.name}"
                        rec_meta["sha256"] = sha256_bytes(aux_bytes)
                except Exception:
                    pass

        if verdict == "入选" and local_gate6 != "skip":
            downloaded_for_g6 = [
                out_dir / str(a["local_relpath"])
                for a in att_records
                if a.get("downloaded") and a.get("local_relpath") and (out_dir / str(a["local_relpath"])).is_file()
            ]
            if not downloaded_for_g6 and local_path.is_file():
                downloaded_for_g6 = [local_path]
            g6_ok, g6_score, g6_msg = run_local_gate6_precheck(
                info_id=pid,
                title=title,
                purchasing_unit=purchasing_unit,
                downloaded_files=downloaded_for_g6,
                min_tech_max=min_tech_max,
                model=gate6_model,
                effort=gate6_effort,
                strict=(local_gate6 == "require"),
                log_fn=state.log,
            )
            if g6_ok is False:
                verdict = "跳过"
                inspection["gates"]["gate6_scorable_tech_floor"] = False
                inspection["evidence"]["gate6_scorable_tech_max"] = g6_score
                reason = f"未满足门槛6（开写前本地双盲预检未通过：{g6_msg}）"
            elif g6_ok is True:
                inspection["gates"]["gate6_scorable_tech_floor"] = True
                inspection["evidence"]["gate6_scorable_tech_max"] = g6_score
                reason = f"{reason}；{g6_msg}"

        rec = {
            "rank": rank,
            "info_id": pid,
            "title": title,
            "area_name": area_name,
            "purchasing_unit": purchasing_unit,
            "publish_time": it.get("publishTime") or "",
            "budget_amount": it.get("budgetAmount"),
            "category": inspection["category"],
            "inspected_file": inspection["inspected_file"],
            "primary_file_sha256": primary_sha,
            "page_count": inspection["page_count"],
            "unit_label": inspection["unit_label"],
            "char_count": inspection["char_count"],
            "gates": inspection["gates"],
            "evidence": inspection["evidence"],
            "package_assignment": inspection["package_assignment"],
            "attachments": att_records,
            "verdict": verdict,
            "reason": reason,
            "checked_at_cst": fmt_cst(ms=True),
        }
        inspected.append(rec)
        if verdict == "入选":
            selected.append(rec)

    report["inspected"] = inspected
    report["selected"] = selected
    report["inspected_count"] = len(inspected)
    report["selected_count"] = len(selected)
    report["completed_at_cst"] = fmt_cst(ms=True)
    (out_dir / "selection-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    write_markdown_reports(out_dir, commitment, beacon, report)
    rc_proc = subprocess.run(
        [sys.executable, str(out_dir / "recheck.py"), "--online", "--require-all-attachments", "--dir", str(out_dir)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if rc_proc.returncode != 0:
        raise RuntimeError(f"门槛 6 顺位递补后独立联网复算未通过：{rc_proc.stderr or rc_proc.stdout}")
    print(rc_proc.stdout)

    if cnb_token and reveal_immediately:
        repo_root = HERE.parent
        upd_files = [
            out_dir / "selection-report.json",
            out_dir / "逐次查验.md",
            out_dir / "每日摘要.md",
        ]
        upd_sha = git_commit_and_push_cnb(
            repo_root=repo_root,
            paths_to_add=upd_files,
            commit_msg=f"chore(draw): gate-6 sequential replacement for {commitment['target_date']}",
            cnb_repo=cnb_repo,
            cnb_token=cnb_token,
            log_fn=state.log,
        )
        cnb_issue_p = out_dir / "cnb-issue.json"
        if cnb_issue_p.is_file():
            cnb_iss = json.loads(cnb_issue_p.read_text(encoding="utf-8"))
            if cnb_iss.get("issue_number"):
                post_cnb_result_comment(
                    cnb_repo=cnb_repo,
                    cnb_token=cnb_token,
                    issue_number=cnb_iss["issue_number"],
                    beacon=beacon,
                    report=report,
                    final_git_sha=upd_sha,
                    log_fn=state.log,
                )
    elif cnb_token:
        print(
            f"[v2.0 晚揭题保护] 门槛 6 顺位递补结果已写入本地 {out_dir / 'selection-report.json'}，"
            "待 5 家交卷指纹锁定后统一执行 `--reveal-only` 推送公开仓库（如需立即揭题请加 --reveal-immediately）。",
            flush=True,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", default=default_yesterday_cst(), help="抽题池截止日期 YYYY-MM-DD（默认昨日北京时间）")
    parser.add_argument("--start-date", default=None, help="可选：合并抽题池起始日期 YYYY-MM-DD")
    parser.add_argument("--auto-sliding", action="store_true", help="自动从上次已开奖批次的次日接力拉取至 --date")
    parser.add_argument("--out-dir", type=Path, help="输出复核包目录（默认 runs/<date>）")
    parser.add_argument("--target-selected", type=int, default=TARGET_SELECTED, help="目标入选数（默认 1）")
    parser.add_argument("--max-inspect", type=int, default=MAX_INSPECT, help="最大核验上限（默认 60）")
    parser.add_argument("--target-round", type=int, help="可选：显式指定 drand 期号（默认自动锁定未来最近一期）")
    parser.add_argument("--lead-seconds", type=int, default=90, help="自动锁定未来 drand 期号的最小提前秒数（默认 90 秒，留足双CA盖章+LFS推送+CNB建单缓冲）")
    parser.add_argument("--cnb-repo", default=os.environ.get("CNB_REPO", DEFAULT_CNB_REPO), help="CNB 公开仓库路径（默认 bidbench2026/bidbench）")
    parser.add_argument(
        "--resume-after-gate6-skip",
        default=None,
        help="当入选项目在云端锁表阶段未过门槛 6（可评技术满分 < 30 分）时，传入跳过依据以严格顺位递补下一候选",
    )
    parser.add_argument("--skip-info-id", type=int, default=None, help="可选：显式指定未过门槛 6 的千里马 info_id")
    parser.add_argument("--match-seq", type=int, default=None, help="正式赛季唯一连续场次号（如 1 对应 #001）")
    parser.add_argument(
        "--reveal-immediately",
        action="store_true",
        help="开奖后立即向公开仓库推送明文名单与题名（v2.0 默认关闭，待 5 家交卷指纹落地或到截止时点再揭题防后台认题）",
    )
    parser.add_argument(
        "--reveal-only",
        action="store_true",
        help="在 5 家交卷指纹锁定（或到达结算截止时间）后，将当期已封存的完整 pool.csv、commitment.json 与查验报告揭晓推送至公开仓库",
    )
    parser.add_argument("--record-draw-video", action="store_true", help="可选：录制抽题终端《全程实录.mp4》（v2.0 默认停做每场双视频）")
    parser.add_argument("--with-summary-video", action="store_true", help="可选：生成抽题配音《总结录像.mp4》（v2.0 默认停做每场双视频）")
    parser.add_argument("--no-record", action="store_true", help="兼容旧参数（v2.0 默认已不录制抽题终端视频）")
    parser.add_argument("--no-summary", action="store_true", help="兼容旧参数（v2.0 默认已不生成抽题配音总结视频）")
    parser.add_argument(
        "--balances-json",
        type=Path,
        default=None,
        help="可选：5 家评测专号最新余额快照 JSON（默认读取上一场 balance_after 及 runs/current_balances.json）",
    )
    parser.add_argument(
        "--skip-balance-gate",
        action="store_true",
        help="仅限离线机制回放：跳过开抽前 5 家余额『至少冗余 1 本标书（>=2 本水位）』硬门禁",
    )
    parser.add_argument(
        "--local-gate6",
        choices=["require", "auto", "skip"],
        default=None,
        help="开写前本地双盲预核门槛 6（可评纯技术满分 >= 30 分）防白烧钱模式（v2.0 晚揭题默认 require，立即揭题默认 auto）",
    )
    parser.add_argument("--min-tech-max", type=float, default=30.0, help="门槛 6 最低可评纯技术满分（默认 30.0）")
    parser.add_argument("--gate6-model", default="gpt-6.2-astra", help="本地门槛 6 预检模型（默认 gpt-6.2-astra）")
    parser.add_argument("--gate6-effort", default="max", help="本地门槛 6 预检推理强度（默认 max）")
    parser.add_argument(
        "--github-repo",
        default=os.environ.get("BIDBENCH_GITHUB_REPO", "wangxiaoshao1998-hue/bidbench"),
        help="用于开奖前锁定评委代码版本的公开 GitHub 仓库 owner/name（默认 wangxiaoshao1998-hue/bidbench）",
    )
    parser.add_argument(
        "--judge-commit-sha",
        default=None,
        help="可选：显式指定开奖前锁定的 40 位公开评标代码 Commit SHA（默认在线读取 --github-repo main HEAD）",
    )
    parser.add_argument(
        "--allow-offline-precommit",
        action="store_true",
        help="仅限离线机制演练：允许在不推送 GitHub/CNB 公网封存 Issue 的情况下运行抽题",
    )
    args = parser.parse_args()
    if args.local_gate6 is None:
        args.local_gate6 = "auto" if args.reveal_immediately else "require"
    args.cnb_token = os.environ.get("CNB_TOKEN", "").strip()

    out_dir = (args.out_dir or (HERE.parent / "runs" / args.date)).resolve()
    if args.reveal_only:
        cnb_issue_path = out_dir / "cnb-issue.json"
        ci = json.loads(cnb_issue_path.read_text(encoding="utf-8")) if cnb_issue_path.is_file() else {}
        is_gh_issue = str(ci.get("platform") or "").lower() == "github"
        if not args.cnb_token and not (is_gh_issue and is_github_cli_authenticated()):
            print("错误：--reveal-only 需要已登录 GitHub CLI（对应 GitHub 封存 Issue）或配置环境变量 CNB_TOKEN。", file=sys.stderr)
            sys.exit(2)
        print(f">>> [v2.0 到点/交卷后揭题] 正在公开完整候选名单、盐值承诺与跳过记录：{out_dir}", flush=True)
        beacon = json.loads((out_dir / "beacon.json").read_text(encoding="utf-8"))
        report = json.loads((out_dir / "selection-report.json").read_text(encoding="utf-8"))
        if is_gh_issue and ci.get("issue_number") and is_github_cli_authenticated():
            post_github_result_comment(
                github_repo=str(ci.get("repo") or args.github_repo),
                issue_number=ci["issue_number"],
                beacon=beacon,
                report=report,
                log_fn=lambda m, _k="info": print(m, flush=True),
            )
        if args.cnb_token:
            repo_root = HERE.parent
            final_sha = git_commit_and_push_cnb(
                repo_root=repo_root,
                paths_to_add=[out_dir],
                commit_msg=f"feat(draw-reveal): reveal sealed pool & selection report for {out_dir.name}",
                cnb_repo=args.cnb_repo,
                cnb_token=args.cnb_token,
                log_fn=lambda m, _k="info": print(m, flush=True),
            )
            cnb_target = (out_dir / "cnb-mirror-issue.json") if (out_dir / "cnb-mirror-issue.json").is_file() else cnb_issue_path
            if cnb_target.is_file():
                ci_cnb = json.loads(cnb_target.read_text(encoding="utf-8"))
                if str(ci_cnb.get("platform") or "CNB").lower() != "github" and ci_cnb.get("issue_number"):
                    post_cnb_result_comment(
                        cnb_repo=args.cnb_repo,
                        cnb_token=args.cnb_token,
                        issue_number=ci_cnb["issue_number"],
                        beacon=beacon,
                        report=report,
                        final_git_sha=final_sha,
                        log_fn=lambda m, _k="info": print(m, flush=True),
                    )
        print(f"<<< [REVEAL DONE] 已完成当期抽题明文揭晓公示：{out_dir}")
        return

    assert_official_precommit_channel_ready(
        match_seq=args.match_seq,
        github_repo=args.github_repo,
        cnb_token=args.cnb_token,
        allow_offline_precommit=bool(args.allow_offline_precommit),
    )

    api_key = os.environ.get("QIANLIMA_API_KEY", "").strip()
    if not api_key:
        print("错误：请先通过环境变量传入千里马 MCP API Key：\n  export QIANLIMA_API_KEY=\"qlm_你的密钥\"", file=sys.stderr)
        sys.exit(2)

    if args.resume_after_gate6_skip:
        if args.local_gate6 != "skip":
            preflight_local_gate6_codex_auth(model=args.gate6_model, strict=(args.local_gate6 == "require"))
        resume_after_gate6_skip(
            out_dir=out_dir,
            api_key=api_key,
            gate6_skip_reason=str(args.resume_after_gate6_skip).strip(),
            skip_info_id=args.skip_info_id,
            cnb_repo=args.cnb_repo,
            cnb_token=args.cnb_token,
            local_gate6=args.local_gate6,
            min_tech_max=args.min_tech_max,
            gate6_model=args.gate6_model,
            gate6_effort=args.gate6_effort,
            reveal_immediately=bool(args.reveal_immediately),
        )
        return

    if not args.skip_balance_gate:
        bal_rep = assert_preflight_balance_gate(
            cases_root=HERE.parent / "cases",
            balances_override_path=args.balances_json.resolve() if args.balances_json else None,
        )
        print(
            "[BALANCE-GATE PASSED] 5 家评测专号余额均已满足『本场 1 本 + 至少冗余 1 本（>=2 本水位）』硬门禁："
            + " | ".join(f"{v['display_name']}≈{v['min_supported_bids']:.1f}本" for v in bal_rep["vendors"]),
            flush=True,
        )

    if args.local_gate6 != "skip":
        preflight_local_gate6_codex_auth(model=args.gate6_model, strict=(args.local_gate6 == "require"))

    args.covered_dates = _resolve_sliding_dates(HERE.parent / "runs", args.start_date, args.date, args.auto_sliding)
    out_dir.mkdir(parents=True, exist_ok=True)
    preview_dir = out_dir / "previews"
    preview_dir.mkdir(exist_ok=True)

    state = LiveState(
        target_date=args.date,
        target_selected=args.target_selected,
        covered_dates=args.covered_dates,
    )

    should_record_draw_video = bool(args.record_draw_video) and not bool(args.no_record)
    should_make_summary_video = bool(args.with_summary_video) and not bool(args.no_summary)

    if not should_record_draw_video:
        run_pipeline(args, api_key, out_dir, state)
    else:
        srv, port = start_live_server(state, preview_dir)
        worker = threading.Thread(target=run_pipeline, args=(args, api_key, out_dir, state), daemon=True)
        worker.start()
        try:
            full_mp4 = out_dir / "全程实录.mp4"
            record_live_console_loop(f"http://127.0.0.1:{port}/", full_mp4, state, worker, fps=4)
        finally:
            worker.join(timeout=10)
            srv.shutdown()

    snap = state.snapshot()
    if snap.get("error"):
        print(f"\n[FAIL] 执行出错：{snap['error']}", file=sys.stderr)
        sys.exit(1)

    if should_make_summary_video:
        print("\n>>> 正在生成配音版《总结录像.mp4》与《总结录像.srt》…", flush=True)
        summary_data = load_run_data(out_dir)
        dur = generate_summary_video(summary_data, out_dir / "总结录像.mp4", out_dir / "总结录像.srt")
        print(f"<<< 总结录像生成完成：{out_dir / '总结录像.mp4'}（时长 {dur:.1f} 秒）", flush=True)

    # v2.0 默认不在 5 家交卷前向公网广播明文题名；仅当显式传入 --reveal-immediately 时立即推送明文，否则待交卷锁定后调用 --reveal-only
    if args.cnb_token and args.reveal_immediately:
        print("\n>>> 正在归档完整抽题复核包至腾讯 CNB 公开仓库…", flush=True)
        repo_root = HERE.parent
        final_sha = git_commit_and_push_cnb(
            repo_root=repo_root,
            paths_to_add=[out_dir],
            commit_msg=f"feat(draw): publish {args.date} verified selection ({len(args.covered_dates)}d pool)",
            cnb_repo=args.cnb_repo,
            cnb_token=args.cnb_token,
            log_fn=lambda m, _k="info": print(m, flush=True),
        )
        cnb_issue_path = out_dir / "cnb-issue.json"
        if cnb_issue_path.exists():
            ci = json.loads(cnb_issue_path.read_text(encoding="utf-8"))
            beacon = json.loads((out_dir / "beacon.json").read_text(encoding="utf-8"))
            report = json.loads((out_dir / "selection-report.json").read_text(encoding="utf-8"))
            post_cnb_result_comment(
                cnb_repo=args.cnb_repo,
                cnb_token=args.cnb_token,
                issue_number=ci["issue_number"],
                beacon=beacon,
                report=report,
                final_git_sha=final_sha,
                log_fn=lambda m, _k="info": print(m, flush=True),
            )
    elif args.cnb_token:
        print(
            f"\n[v2.0 防公网提前泄题] 开奖前加密指纹已公示；明文候选池与中签题名暂封存于本地 {out_dir}，"
            "请在 5 家交卷指纹锁定（或到达结算截止时间）后执行 `--reveal-only` 全量揭晓。",
            flush=True,
        )

    print(f"\n=== 本次抽题全流程已完成！输出目录：{out_dir} ===")


if __name__ == "__main__":
    main()
