"""BidBench 每日抽题固定配置（v1.0）。

所有公开检索口径、随机信标节点、排序算法和四条验件硬门槛均集中锁定在此文件。
严禁在代码中硬编码 API Key；运行时从环境变量 QIANLIMA_API_KEY 读取。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = "v2.0"
MCP_URL = "https://aimcp.qianlima.com/mcp"

# 拆封正文核验项目总预算下限：30 万元人民币（不设上限；未公开预算、费率标、单价框架标正常放行）
MIN_TOTAL_BUDGET_YUAN = 300_000

# drand 主网默认链（每 30 秒一期）
DRAND_NETWORK = "default"
DRAND_GENESIS_TIME = 1595431050
DRAND_PERIOD_SECONDS = 30
DRAND_HOSTS = (
    "api.drand.sh",
    "api2.drand.sh",
)

# 每日目标入选数与最大核验硬上限（v1.1 起每日只抽 1 道唯一真题，命中第 1 个合格招标文件即停，杜绝“多抽挑一”）
TARGET_SELECTED = 1
MAX_INSPECT = 60

# 锁定的千里马公开 MCP 检索条件（不含日期，日期由目标前一日填充）
LOCKED_QUERY_TEMPLATE: dict[str, Any] = {
    "keywordGroups": [
        {
            "keywords": ["评分标准", "评标办法", "评分细则", "评审标准", "综合评分"],
            "matchScopes": [10],
        },
        {
            "keywords": ["技术方案", "技术标", "施工组织", "服务方案", "技术部分"],
            "matchScopes": [10],
        },
    ],
    "infoTypes": {"0": [3]},
    "hasAnnex": 1,
    "procurementMethods": [0, 1, 2],
    "sortType": 1,
    "numPerPage": 100,
}

# 6 条验件死标准（客观纸面判定，门槛 1-5 本地拆封核验，门槛 6 云端开写前双盲锁表核验）
GATE_DEFINITIONS = [
    ("gate1_tender_body", "门槛1·真招标文件正文"),
    ("gate2_tech_requirement", "门槛2·明确要求编技术标"),
    ("gate3_scoring_criteria", "门槛3·自带可单卷独立评分标准(无按名次排位)"),
    ("gate4_readable_unique", "门槛4·可读且不重复"),
    ("gate5_budget_floor", "门槛5·总预算≥30万(未公开/费率放行)"),
    ("gate6_scorable_tech_floor", "门槛6·可评纯技术满分≥30分(云端锁表核验)"),
]


def build_query_params(target_date: str) -> dict[str, Any]:
    """根据目标日期（YYYY-MM-DD，北京时间前一日）构造完整检索参数。"""
    params = dict(LOCKED_QUERY_TEMPLATE)
    params["beginTime"] = f"{target_date} 00:00:00"
    params["endTime"] = f"{target_date} 23:59:59"
    return params


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def draw_sort_key(randomness: str, info_id: int) -> tuple[str, int]:
    """确定性无放回等概率排序键：SHA-256(f'{randomness}|{info_id}') 升序。"""
    digest = hashlib.sha256(f"{randomness}|{int(info_id)}".encode("ascii")).hexdigest()
    return (digest, int(info_id))


def package_sort_key(randomness: str, info_id: int, pkg_index: int) -> tuple[str, int]:
    """多标包项目确定性选包排序键。"""
    digest = hashlib.sha256(f"{randomness}|{int(info_id)}|pkg|{int(pkg_index)}".encode("ascii")).hexdigest()
    return (digest, int(pkg_index))


def drand_round_time(round_num: int) -> int:
    """返回指定 drand 主网期号对应的 Unix 时间戳（秒）。"""
    return DRAND_GENESIS_TIME + (int(round_num) - 1) * DRAND_PERIOD_SECONDS


def next_future_drand_round(now_ts: float, min_lead_seconds: int = 18) -> tuple[int, int]:
    """返回距离 now_ts 至少 min_lead_seconds 秒之后的最近一期尚未开奖的 drand 期号及其开奖时间戳。"""
    target_min_ts = now_ts + min_lead_seconds
    steps = int((target_min_ts - DRAND_GENESIS_TIME) // DRAND_PERIOD_SECONDS) + 1
    round_num = steps + 1
    round_ts = drand_round_time(round_num)
    while round_ts < target_min_ts:
        round_num += 1
        round_ts = drand_round_time(round_num)
    return round_num, round_ts
