#!/usr/bin/env python3
"""BidBench 每日抽题独立第三方复算脚本（纯 Python 3 标准库，零外部依赖）。

用法（放在当日复核包目录内运行）：
    python3 recheck.py            # 离线核验全部哈希、RFC3161 公章、CNB 封存时序、排序一致性与附件指纹
    python3 recheck.py --online   # 同时联网比对两个独立 drand 公开节点（若提供 CNB_TOKEN 则一并联网核对 CNB Issue）
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen

DRAND_HOSTS = ("api.drand.sh", "api2.drand.sh")
DRAND_GENESIS_TIME = 1595431050
DRAND_PERIOD_SECONDS = 30


def check(cond: bool, msg: str) -> None:
    if not cond:
        raise ValueError(msg)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def draw_sort_key(randomness: str, info_id: int) -> tuple[str, int]:
    return (hashlib.sha256(f"{randomness}|{int(info_id)}".encode("ascii")).hexdigest(), int(info_id))


def drand_round_time(round_num: int) -> int:
    return DRAND_GENESIS_TIME + (int(round_num) - 1) * DRAND_PERIOD_SECONDS


def fetch_json(url: str, headers: dict[str, str] | None = None) -> dict:
    hdrs = {"User-Agent": "BidBench-Recheck/1.0", "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    req = Request(url, headers=hdrs)
    with urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def find_openssl_and_cafile() -> tuple[str | None, str | None]:
    openssl_bin = None
    for cand in ("/opt/homebrew/opt/openssl@3/bin/openssl", "/opt/homebrew/bin/openssl", "/usr/bin/openssl", "openssl"):
        try:
            res = subprocess.run([cand, "version"], capture_output=True, text=True)
            if res.returncode == 0 and "OpenSSL" in res.stdout:
                openssl_bin = cand
                break
        except Exception:
            continue
    if not openssl_bin:
        return None, None

    try:
        import certifi  # type: ignore

        c_where = certifi.where()
        if c_where and Path(c_where).exists():
            return openssl_bin, c_where
    except Exception:
        pass

    for ca in (
        "/etc/ssl/certs/ca-certificates.crt",
        "/opt/homebrew/etc/openssl@3/cert.pem",
        "/etc/ssl/cert.pem",
        "/opt/homebrew/lib/python3.13/site-packages/certifi/cacert.pem",
    ):
        if Path(ca).exists():
            return openssl_bin, ca
    return openssl_bin, None


def _is_lfs_pointer(path: Path) -> bool:
    if not path.exists() or path.stat().st_size >= 512:
        return False
    return path.read_bytes()[:80].startswith(b"version https://git-lfs.github.com/spec/v1")


def verify_tsa_stamps(
    base: Path,
    commitment_path: Path,
    commitment: dict,
    round_ts: int,
    *,
    allow_no_openssl: bool = False,
) -> None:
    tsa_meta_path = base / "tsa-timestamps.json"
    proto = str(commitment.get("protocol_version") or "v1.0")
    if not tsa_meta_path.exists():
        check(proto == "v1.0", "缺少权威时间戳清单 tsa-timestamps.json（v1.1+ 严禁缺失）！")
        return
    records = json.loads(tsa_meta_path.read_text(encoding="utf-8"))
    check(isinstance(records, list) and len(records) >= 1, "tsa-timestamps.json 记录为空！")
    openssl_bin, cafile = find_openssl_and_cafile()
    if not (openssl_bin and cafile):
        check(
            allow_no_openssl,
            "未检测到可用 OpenSSL 或根证书库（CAfile），无法执行 RFC3161 数字签名真伪核验！请安装 openssl/ca-certificates 或显式传入 --allow-no-openssl。",
        )

    verified_count = 0
    for rec in records:
        tsr_path = base / rec["tsr_file"]
        check(tsr_path.exists(), f"缺少时间戳凭证文件：{rec['tsr_file']}")
        target_name = str(rec.get("stamped_target_file") or "").strip()
        stamped_data_path = (base / target_name) if target_name else commitment_path
        check(stamped_data_path.exists(), f"缺少时间戳被签原文件：{stamped_data_path.name}")
        stamped_unix = float(rec["stamped_at_unix"])
        check(
            stamped_unix < round_ts,
            f"{rec['provider']} 时间戳 ({rec['stamped_at_utc']}) 不早于 drand 开奖时间！",
        )
        lead = round_ts - stamped_unix
        if openssl_bin and cafile:
            txt_proc = subprocess.run(
                [openssl_bin, "ts", "-reply", "-in", str(tsr_path), "-text"],
                capture_output=True,
                text=True,
                check=True,
            )
            m = re.search(r"Time stamp:\s*([A-Z][a-z]{2}\s+\d+\s+\d{2}:\d{2}:\d{2}\s+\d{4})\s*GMT", txt_proc.stdout)
            check(m is not None, f"无法从 {rec['tsr_file']} 公章内部解析 CA 签发 GMT 时间！")
            assert m is not None
            parsed = datetime.strptime(re.sub(r"\s+", " ", m.group(1).strip()), "%b %d %H:%M:%S %Y").replace(
                tzinfo=timezone.utc
            )
            check(parsed.timestamp() < round_ts, f"{rec['provider']} 公章内部时间不早于开奖时间！")
            check(
                abs(parsed.timestamp() - stamped_unix) <= 2.0,
                f"{rec['provider']} tsa-timestamps.json 声称时间与 .tsr 公章内部 CA 签发时间不符（疑似篡改）！",
            )
            ver_proc = subprocess.run(
                [openssl_bin, "ts", "-verify", "-data", str(stamped_data_path), "-in", str(tsr_path), "-CAfile", cafile],
                capture_output=True,
                text=True,
            )
            check(
                ver_proc.returncode == 0 and "Verification: OK" in ver_proc.stdout,
                f"{rec['provider']} RFC3161 数字签名验签未通过（target={stamped_data_path.name}）：{ver_proc.stderr.strip()[:160]}",
            )
            verified_count += 1
            print(
                f"[PASS]    ↳ {rec['provider']} 权威时间戳公章根证书验签通过（锁定 {stamped_data_path.name}，早于开奖 {lead:.1f} 秒：{rec['stamped_at_utc']}）。"
            )
        else:
            print(f"[WARN]    ↳ 已显式跳过 OpenSSL 签名验签，仅核对 {rec['provider']} 记录时序（早于开奖 {lead:.1f} 秒）。")

    if openssl_bin and cafile:
        check(verified_count >= 1, "没有任何一枚 RFC3161 公章通过 OpenSSL 根证书链验签！")


def verify_cnb_issue(base: Path, commitment: dict, round_ts: int, online: bool) -> None:
    cnb_path = base / "cnb-issue.json"
    if not cnb_path.exists():
        check(
            commitment.get("match_seq") is None,
            f"正式赛季场次 (#{commitment.get('match_seq')}) 缺少开奖前公网登记凭证 cnb-issue.json（禁止仅凭本地离线时间戳代替公网预先公示）！",
        )
        return
    cnb = json.loads(cnb_path.read_text(encoding="utf-8"))
    platform = str(cnb.get("platform") or "CNB")
    created_unix = float(cnb["created_at_unix"])
    check(created_unix < round_ts, f"{platform} 封存 Issue 创建时间不早于 drand 开奖时间！")
    lead = round_ts - created_unix
    print(f"[PASS]    ↳ {platform} 公开封存 Issue #{cnb['issue_number']} 服务器时间早于开奖 {lead:.1f} 秒：{cnb['web_url']}")

    if not online:
        return

    remote: dict | None = None
    if platform.lower() == "github":
        # GitHub 公开仓库 REST API 无需任何令牌即可由任意第三方直接联网核验服务器 created_at 与承诺正文；
        # 若出口共享 IP 触发 GitHub 匿名 60次/小时限流 (HTTP 403/429)，自动回退读取环境变量令牌或本机 gh CLI 认证通道。
        gh_url = f"https://api.github.com/repos/{cnb['repo']}/issues/{cnb['issue_number']}"
        gh_tok = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
        gh_headers = {"Authorization": f"Bearer {gh_tok}"} if gh_tok else None
        try:
            remote = fetch_json(gh_url, headers=gh_headers)
        except Exception as exc_gh:
            err_s = str(exc_gh)
            if "403" in err_s or "429" in err_s:
                for gh_cand in ("/opt/homebrew/bin/gh", "/usr/local/bin/gh", "gh"):
                    try:
                        gh_p = subprocess.run(
                            [gh_cand, "api", f"repos/{cnb['repo']}/issues/{cnb['issue_number']}"],
                            capture_output=True,
                            text=True,
                            timeout=15,
                        )
                        if gh_p.returncode == 0 and gh_p.stdout.strip():
                            remote = json.loads(gh_p.stdout)
                            break
                    except Exception:
                        continue
            if remote is None:
                raise
    else:
        cnb_token = os.environ.get("CNB_TOKEN", "").strip()
        if cnb_token:
            remote = fetch_json(
                f"https://api.cnb.cool/{cnb['repo']}/-/issues/{cnb['issue_number']}",
                headers={"Authorization": f"Bearer {cnb_token}"},
            )

    if remote is not None:
        check(remote.get("created_at") == cnb["created_at"], f"{platform} 远端 Issue 创建时间与本地记录不一致！")
        body = str(remote.get("body") or "")
        salted_commit = str(commitment.get("salted_pool_commitment_sha256") or "").strip()
        has_plain_sha = commitment["pool_sha256"] in body
        has_salted_sha = bool(salted_commit) and (
            f"SEALED_UNTIL_SUBMISSION_LOCK:{salted_commit}" in body or salted_commit in body
        )
        check(
            has_plain_sha or has_salted_sha,
            f"{platform} 远端 Issue 正文未包含正确的 pool.csv SHA-256 或开奖前加盐承诺指纹 salted_pool_commitment_sha256！",
        )
        check(str(commitment["target_round"]) in body, f"{platform} 远端 Issue 正文未包含锁定的目标期号！")
        print(f"[PASS]    ↳ 已联网核对 {platform} 官方 API Issue #{cnb['issue_number']} 正文承诺指纹与服务器时间戳一致。")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--online", action="store_true", help="联网核对两个独立 drand 公开节点")
    parser.add_argument("--dir", type=Path, default=Path(__file__).resolve().parent, help="复核包目录")
    parser.add_argument("--allow-missing-lfs", action="store_true", help="显式允许跳过未拉取的 Git LFS 指针文件")
    parser.add_argument("--require-all-attachments", action="store_true", help="本机抽题现场模式：强制要求 runs/<date>/attachments/ 下全部已下载原件存在")
    parser.add_argument("--allow-no-openssl", action="store_true", help="显式允许在缺少本地 OpenSSL 时跳过 .tsr 签名验签")
    args = parser.parse_args()

    base = args.dir.resolve()
    commitment_path = base / "commitment.json"
    pool_path = base / "pool.csv"
    beacon_path = base / "beacon.json"
    report_path = base / "selection-report.json"

    for p in (commitment_path, pool_path, beacon_path, report_path):
        check(p.exists(), f"缺少必需复核文件：{p.name}")

    commitment = json.loads(commitment_path.read_text(encoding="utf-8"))
    beacon = json.loads(beacon_path.read_text(encoding="utf-8"))
    report = json.loads(report_path.read_text(encoding="utf-8"))

    recheck_self = base / "recheck.py"
    if commitment.get("script_sha256") and recheck_self.exists():
        check(
            sha256_file(recheck_self) == commitment["script_sha256"],
            "目录内 recheck.py 的 SHA-256 与开奖前 commitment.json 锁定的 script_sha256 不符（复算脚本被篡改）！",
        )

    # 1. 校验 pool.csv 完整性、升序唯一、SHA-256 指纹与 v2.0 开奖前加盐承诺闭合
    actual_pool_sha = sha256_file(pool_path)
    check(actual_pool_sha == commitment["pool_sha256"], "pool.csv 的 SHA-256 与开奖前封存 commitment.json 不符！")

    salted_expected = str(commitment.get("salted_pool_commitment_sha256") or "").strip()
    pool_salt_hex = str(commitment.get("pool_salt_hex") or "").strip()
    public_precommit_path = base / "public-precommit.json"
    if salted_expected or public_precommit_path.exists():
        check(len(pool_salt_hex) >= 32, "commitment.json 缺少合法 128-bit+ 随机盐 pool_salt_hex！")
        recalc_salted = sha256_bytes(f"{pool_salt_hex}|{actual_pool_sha}".encode("ascii"))
        check(
            recalc_salted == salted_expected,
            f"加盐名单承诺核验失败：SHA256(salt|pool_sha256)={recalc_salted} != commitment 记录 {salted_expected}",
        )
        if public_precommit_path.exists():
            pub_pre = json.loads(public_precommit_path.read_text(encoding="utf-8"))
            for k_chk in (
                "protocol_version",
                "match_seq",
                "judge_git_commit_sha",
                "pool_count",
                "salted_pool_commitment_sha256",
                "script_sha256",
                "target_round",
            ):
                if k_chk in pub_pre or k_chk in commitment:
                    check(
                        pub_pre.get(k_chk) == commitment.get(k_chk),
                        f"public-precommit.json 字段 {k_chk} ({pub_pre.get(k_chk)}) 与 commitment.json ({commitment.get(k_chk)}) 不一致！",
                    )
            print(f"[PASS]    ↳ v2.0 开奖前公开加盐承诺指纹闭合核验通过（salted={recalc_salted[:16]}...）。")

    pool_ids: list[int] = []
    with pool_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for idx, row in enumerate(reader, 1):
            seq = int(row["seq"])
            pid = int(row["info_id"])
            check(seq == idx, f"pool.csv 顺序号不连续：第 {idx} 行为 {seq}")
            pool_ids.append(pid)

    check(len(pool_ids) == int(commitment["pool_count"]), "pool.csv 条数与 commitment.json 不符")
    check(pool_ids == sorted(set(pool_ids)), "pool.csv 存在重复 ID 或未按升序排列")
    print(f"[PASS] 1. 名单指纹校验通过：{len(pool_ids)} 条唯一公告，SHA-256 = {actual_pool_sha[:16]}...")

    # 2. 校验先封存、后开奖时序 + 第三方权威时间戳 & CNB 封存凭证
    target_round = int(commitment["target_round"])
    round_ts = drand_round_time(target_round)
    committed_ts = float(commitment["committed_at_unix"])
    if commitment.get("precommit_strict", True):
        check(
            committed_ts < round_ts,
            f"封存时间晚于开奖时间（committed={committed_ts}, round_ts={round_ts}），违反先封存后开奖原则！",
        )
        lead = round_ts - committed_ts
        print(f"[PASS] 2. 先封存后开奖时序通过：名单在 drand 第 {target_round} 期开奖前 {lead:.1f} 秒已封存。")
        verify_tsa_stamps(base, commitment_path, commitment, round_ts, allow_no_openssl=args.allow_no_openssl)
        verify_cnb_issue(base, commitment, round_ts, args.online)
    else:
        print(f"[NOTE] 2. 本次为历史回放模式（precommit_strict=false），跳过先封存时序硬校验。")

    # 3. 校验 drand 随机数与签名一致性
    check(int(beacon["round"]) == target_round, "beacon.json 期号与 commitment.json 锁定目标期号不一致！")
    seed = beacon["randomness"]
    sig_digest = sha256_bytes(bytes.fromhex(beacon["signature"]))
    check(sig_digest == seed, "drand 签名的 SHA-256 摘要与 randomness 不一致！")
    print(f"[PASS] 3. 本地 drand 签名摘要校验通过：第 {target_round} 期，randomness = {seed[:16]}...")

    if args.online:
        for host in DRAND_HOSTS:
            remote = fetch_json(f"https://{host}/public/{target_round}")
            for k in ("round", "randomness", "signature", "previous_signature"):
                check(remote[k] == beacon[k], f"联网节点 {host} 字段 {k} 与本地 beacon.json 不一致！")
            print(f"[PASS]    ↳ 联网节点 https://{host}/public/{target_round} 核对 100% 一致。")

    # 4. 复算全量确定性排序，核对查验顺序无跳号、无挑题
    ranked_ids = sorted(pool_ids, key=lambda pid: draw_sort_key(seed, pid))
    inspected = report["inspected"]
    target_selected = int(commitment.get("target_selected", 5))
    max_inspect = int(commitment.get("max_inspect", 60))

    check(len(inspected) <= max_inspect, f"核验条数 {len(inspected)} 超过预设上限 {max_inspect}")
    expected_prefix = ranked_ids[: len(inspected)]
    actual_checked = [int(item["info_id"]) for item in inspected]
    check(actual_checked == expected_prefix, "实际查验顺序与复算出的随机全排列不符（存在跳号或篡改顺序）！")
    print(f"[PASS] 4. 全量 {len(pool_ids)} 条随机排序复算通过：已查 {len(inspected)} 条顺序 100% 严格吻合。")

    # 预建同仓库 cases/ 中签归档原件索引（支持 input/ 下多附件全量哈希贯通核验）
    archived_case_files: dict[int, Path] = {}
    archived_case_by_sha: dict[tuple[int, str], Path] = {}
    cases_root = base.parent.parent / "cases"
    if cases_root.exists():
        for cdir in cases_root.iterdir():
            cfg_p = cdir / "case-config.json"
            if cdir.is_dir() and cfg_p.exists():
                try:
                    c_cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
                    if str(c_cfg.get("draw_batch") or "") == str(commitment.get("target_date") or base.name):
                        q_id = int(c_cfg["qianlima_info_id"])
                        inp_rel = c_cfg.get("input_file") or c_cfg.get("input_pdf")
                        if inp_rel and (cdir / inp_rel).exists():
                            archived_case_files[q_id] = cdir / inp_rel
                        inp_dir = cdir / "input"
                        if inp_dir.is_dir():
                            for f_in in inp_dir.rglob("*"):
                                if f_in.is_file() and not _is_lfs_pointer(f_in):
                                    archived_case_by_sha[(q_id, sha256_file(f_in))] = f_in
                except Exception:
                    pass

    # 5. 校验逐条决定、达标即停与入选清单
    selected_ids: list[int] = []
    verified_att_count = 0
    gitignored_att_count = 0
    for idx, item in enumerate(inspected, 1):
        pid = int(item["info_id"])
        check(int(item["rank"]) == idx, f"第 {idx} 条顺位编号异常")
        check(item["verdict"] in ("入选", "跳过"), f"ID={pid} 缺少合法结论")
        check(str(item.get("reason", "")).strip() != "", f"ID={pid} 缺少判定理由")
        check(len(selected_ids) < target_selected, f"已在第 {idx-1} 条前凑满 {target_selected} 题却仍继续查验！")
        if item["verdict"] == "入选":
            selected_ids.append(pid)

        for att in item.get("attachments", []):
            rel_path = att.get("local_relpath")
            if rel_path and att.get("sha256"):
                fp = base / rel_path
                target_fp: Path | None = (
                    fp
                    if fp.exists()
                    else (
                        None
                        if args.require_all_attachments
                        else (archived_case_by_sha.get((pid, str(att["sha256"]))) or archived_case_files.get(pid))
                    )
                )
                if target_fp is not None:
                    if _is_lfs_pointer(target_fp):
                        check(
                            args.allow_missing_lfs,
                            f"附件 {target_fp} 仅为未拉取的 Git LFS 指针！请先执行 `git lfs pull`（或显式加 --allow-missing-lfs）。",
                        )
                    else:
                        actual_hash = sha256_file(target_fp)
                        check(actual_hash == att["sha256"], f"附件 {target_fp} 的 SHA-256 校验失败！")
                        verified_att_count += 1
                else:
                    check(
                        not args.require_all_attachments,
                        f"本机抽题现场模式下缺失已下载附件：{rel_path}",
                    )
                    gitignored_att_count += 1

    reported_selected = [int(x["info_id"]) for x in report["selected"]]
    check(selected_ids == reported_selected, "入选清单与逐条查验记录不一致！")
    check(len(set(selected_ids)) == len(selected_ids) <= target_selected, "入选 ID 存在重复或超出目标题数！")
    if len(selected_ids) < target_selected:
        expected_exhaust = min(max_inspect, len(pool_ids))
        check(
            len(inspected) == expected_exhaust,
            f"未凑满目标题数 ({len(selected_ids)}/{target_selected}) 却提前在 {len(inspected)}/{expected_exhaust} 条中止查验！",
        )
    att_note = f"实件核对 {verified_att_count} 份" + (
        f"（另 {gitignored_att_count} 份未中签原始附件按 .gitignore 仅存 SHA-256 指纹）" if gitignored_att_count else ""
    )
    print(f"[PASS] 5. 逐条判定、达标即停与附件指纹校验通过（{att_note}）：共入选 {len(selected_ids)}/{target_selected} 题。")

    print("\n=== 复核通过的入选清单 ===")
    for i, s in enumerate(report["selected"], 1):
        print(f"  {i}. [顺位#{s['rank']}] ID={s['info_id']} | {s.get('area_name', '')} | {s['title']}")

    dt_str = datetime.fromtimestamp(round_ts).strftime("%Y-%m-%d %H:%M:%S")
    print(f"\n全部核验项均通过（drand 期号 {target_round}，开奖本地时间 {dt_str}）。")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[FAIL] 复核失败：{exc}", file=sys.stderr)
        sys.exit(1)
