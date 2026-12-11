#!/usr/bin/env python3
"""BidBench 搜索者视角 SEO 标签规范与自动校验器。

严格遵循真实投标人检索习惯：
1. 绝不使用「XX与XX」目录式拼接词、地名词、采购单位词或招标方式词；
2. 单题所有标签严格按「单点行业 + 标书 | 技术标 | (施工|服务|技术)方案」构造；
3. 顶部主聚合词固定 3 个自动适配方案大类（施工方案 / 服务方案 / 技术方案），
   加上单题 3 个单点行业检索词，整道题总标签数严格控制在 4 个（硬上限 <= 5 个）。
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

MAX_TOTAL_TAGS_PER_CASE = 5
VALID_TAG_SUFFIXES = ("施工方案", "服务方案", "技术方案", "施工组织设计", "技术标", "标书")

# 顶部 3 个自动适配方案主聚合页（严格对应 工程->施工方案、服务->服务方案、货物/信息化->技术方案）
PRIMARY_SCHEME_HUBS: dict[str, dict[str, str]] = {
    "施工方案": {
        "name": "施工方案",
        "slug": "shigong-fangan",
        "kind": "hub",
        "seo_title": "施工方案_工程技术标与施工组织设计AI生成实测对比 | BidBench",
        "h1": "施工方案与工程技术标 AI 实测对比",
        "seo_description": "基于全国公开工程招标文件随机盲抽，同台实测主流AI标书软件生成施工方案、施工组织设计与工程技术标的得分表现，公开原版Word下载与逐条扣分证据。",
        "focus_points": "施组工序闭环、工期日历天红线、危大与动火安全防护、主材搭接国标参数、质保期响应",
    },
    "服务方案": {
        "name": "服务方案",
        "slug": "fuwu-fangan",
        "kind": "hub",
        "seo_title": "服务方案_服务类技术标AI生成实测对比与范本下载 | BidBench",
        "h1": "服务方案与服务类技术标 AI 实测对比",
        "seo_description": "基于真实服务类采购文件随机盲抽，同台实测主流AI标书软件生成物业、配送、保险、运维等服务方案与技术标的真实质量，公开原版Word下载与评分核验。",
        "focus_points": "人员排班配置、服务响应时限 SLA、应急兜底预案、考核扣罚边界、防软件模板串味",
    },
    "技术方案": {
        "name": "技术方案",
        "slug": "jishu-fangan",
        "kind": "hub",
        "seo_title": "技术方案_设备采购与信息化技术标AI生成实测对比 | BidBench",
        "h1": "技术方案与采购技术标 AI 实测对比",
        "seo_description": "基于真实货物采购与信息化招标文件随机盲抽，同台实测主流AI标书软件生成技术方案、供货安装方案与技术标的真实得分，公开原版Word下载与参数核验。",
        "focus_points": "技术参数逐条响应、供货安装调试计划、验收检测标准、备品备件与售后维保承诺",
    },
}

# 常用招投标行业检索词拼音映射表（保证静态 URL 纯 ASCII 可读、稳定不漂移）
KNOWN_TAG_SLUGS: dict[str, str] = {
    "施工方案": "shigong-fangan",
    "服务方案": "fuwu-fangan",
    "技术方案": "jishu-fangan",
    "防水标书": "fangshui-biaoshu",
    "防水技术标": "fangshui-jishubiao",
    "防水施工方案": "fangshui-shigong-fangan",
    "屋面防水施工方案": "wumian-fangshui-shigong-fangan",
    "商业保险标书": "shangye-baoxian-biaoshu",
    "保险技术标": "baoxian-jishubiao",
    "商业保险服务方案": "shangye-baoxian-fuwu-fangan",
    "意外险标书": "yiwaixian-biaoshu",
    "意外险服务方案": "yiwaixian-fuwu-fangan",
    "食材配送标书": "shicai-peisong-biaoshu",
    "粮油配送技术标": "liangyou-peisong-jishubiao",
    "食材配送服务方案": "shicai-peisong-fuwu-fangan",
    "公路养护标书": "gonglu-yanghu-biaoshu",
    "交安设施技术标": "jiaoan-sheshi-jishubiao",
    "公路养护施工方案": "gonglu-yanghu-shigong-fangan",
    "治安监控标书": "zhian-jiankong-biaoshu",
    "安防监控技术标": "anfang-jiankong-jishubiao",
    "安防监控技术方案": "anfang-jiankong-jishufangan",
    "装修标书": "zhuangxiu-biaoshu",
    "装修技术标": "zhuangxiu-jishubiao",
    "装修施工方案": "zhuangxiu-shigong-fangan",
    "市政标书": "shizheng-biaoshu",
    "市政技术标": "shizheng-jishubiao",
    "市政施工方案": "shizheng-shigong-fangan",
    "物业标书": "wuye-biaoshu",
    "物业技术标": "wuye-jishubiao",
    "物业服务方案": "wuye-fuwu-fangan",
    "保洁标书": "baojie-biaoshu",
    "保洁服务方案": "baojie-fuwu-fangan",
    "安保标书": "anbao-biaoshu",
    "安保服务方案": "anbao-fuwu-fangan",
    "绿化标书": "lvhua-biaoshu",
    "园林绿化施工方案": "yuanlin-lvhua-shigong-fangan",
    "弱电标书": "ruodian-biaoshu",
    "弱电施工方案": "ruodian-shigong-fangan",
    "消防标书": "xiaofang-biaoshu",
    "消防施工方案": "xiaofang-shigong-fangan",
    "医疗设备标书": "yiliao-shebei-biaoshu",
    "医疗设备技术方案": "yiliao-shebei-jishu-fangan",
    "办公家具标书": "bangong-jiaju-biaoshu",
    "办公家具技术方案": "bangong-jiaju-jishu-fangan",
    "软件开发标书": "ruanjian-kaifa-biaoshu",
    "软件技术方案": "ruanjian-jishu-fangan",
    "运维服务方案": "yunwei-fuwu-fangan",
}

SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def adapt_scheme_hub(procurement_type: str, title: str = "") -> str:
    """根据项目性质自动适配『施工方案 / 服务方案 / 技术方案』后缀。"""
    t = f"{procurement_type} {title}"
    if any(k in t for k in ("防水", "施工", "修缮", "改造", "工程", "建筑", "装修", "市政", "道路", "管网", "养护", "绿化", "机电安装")):
        return "施工方案"
    if any(k in t for k in ("保险", "物业", "保洁", "安保", "保安", "餐饮", "食堂", "食材", "粮", "配送", "运维", "咨询", "服务", "监理", "审计", "培训")):
        return "服务方案"
    if "工程" in procurement_type:
        return "施工方案"
    if "服务" in procurement_type:
        return "服务方案"
    return "技术方案"


def make_ascii_slug(tag_name: str, candidate_slug: str | None = None) -> str:
    """生成稳定、纯小写 ASCII 连字符的 SEO URL slug。"""
    name = tag_name.strip()
    if name in KNOWN_TAG_SLUGS:
        return KNOWN_TAG_SLUGS[name]
    if candidate_slug:
        cleaned = re.sub(r"[^a-z0-9-]+", "-", candidate_slug.lower()).strip("-")
        cleaned = re.sub(r"-{2,}", "-", cleaned)
        if SLUG_PATTERN.match(cleaned):
            return cleaned
    try:
        from pypinyin import lazy_pinyin  # type: ignore

        py = "-".join(lazy_pinyin(name))
        py = re.sub(r"[^a-z0-9-]+", "-", py.lower()).strip("-")
        py = re.sub(r"-{2,}", "-", py)
        if SLUG_PATTERN.match(py):
            return py
    except Exception:
        pass
    suffix_map = [
        ("施工方案", "shigong-fangan"),
        ("服务方案", "fuwu-fangan"),
        ("技术方案", "jishu-fangan"),
        ("施工组织设计", "shigong-zuzhi-sheji"),
        ("技术标", "jishubiao"),
        ("标书", "biaoshu"),
    ]
    short_hash = hashlib.sha1(name.encode("utf-8")).hexdigest()[:6]
    for cn_sfx, en_sfx in suffix_map:
        if name.endswith(cn_sfx):
            return f"topic-{short_hash}-{en_sfx}"
    return f"tag-{short_hash}"


def sanitize_and_validate_seo(
    raw_seo: dict[str, Any] | None,
    *,
    title: str,
    procurement_type: str = "",
) -> dict[str, Any]:
    """清洗并强校验单题 SEO 元数据，确保 100% 符合搜索词公式且总词数 <= 5。"""
    raw_seo = raw_seo or {}
    hub_name = raw_seo.get("primary_hub") or adapt_scheme_hub(procurement_type, title)
    if hub_name not in PRIMARY_SCHEME_HUBS:
        hub_name = adapt_scheme_hub(procurement_type, title)
    hub_meta = PRIMARY_SCHEME_HUBS[hub_name]

    cleaned_tags: list[dict[str, str]] = []
    seen_names: set[str] = {hub_name}

    for item in raw_seo.get("search_tags", []):
        if isinstance(item, str):
            t_name, t_slug = item.strip(), None
        elif isinstance(item, dict):
            t_name = str(item.get("name", "")).strip()
            t_slug = str(item.get("slug", "")).strip() or None
        else:
            continue

        if not t_name or t_name in seen_names:
            continue
        # 剔除后台目录式拼接词（含“与/及/和/、//”）
        if any(sep in t_name for sep in ("与", "及", "/", "、", " ")):
            continue
        # 若未带标书检索后缀，自动补齐适配方案后缀
        if not t_name.endswith(VALID_TAG_SUFFIXES):
            t_name = f"{t_name}{hub_name}"
        if t_name in seen_names or len(t_name) > 14:
            continue

        seen_names.add(t_name)
        cleaned_tags.append(
            {
                "name": t_name,
                "slug": make_ascii_slug(t_name, t_slug),
                "kind": "topic",
            }
        )
        # 主聚合词(1) + 细分检索词(最多 4) <= 5
        if 1 + len(cleaned_tags) >= MAX_TOTAL_TAGS_PER_CASE:
            break

    if not cleaned_tags:
        fallback = infer_default_tags(title=title, procurement_type=procurement_type)
        return fallback

    all_tags = [
        {"name": hub_meta["name"], "slug": hub_meta["slug"], "kind": "hub"},
        *cleaned_tags,
    ][:MAX_TOTAL_TAGS_PER_CASE]

    core_kw = cleaned_tags[0]["name"]
    seo_title = raw_seo.get("seo_title") or f"{title}：{core_kw}AI生成实测对比 | BidBench"
    seo_desc = raw_seo.get("seo_description") or (
        f"基于真实招标文件《{title}》，在零人工干预条件下同台实测主流AI标书软件生成"
        f"{'、'.join(t['name'] for t in cleaned_tags[:3])}的得分表现，公开原版Word下载与逐条原文核验。"
    )

    return {
        "primary_hub": hub_meta["name"],
        "primary_hub_slug": hub_meta["slug"],
        "search_tags": cleaned_tags,
        "all_tags": all_tags,
        "seo_title": seo_title,
        "seo_description": seo_desc,
    }


def infer_default_tags(title: str, procurement_type: str = "") -> dict[str, Any]:
    """针对尚未跑 LLM 提取的排队真题，按标题精准推导用户检索视角 Tag（总词数 4 个 <= 5）。"""
    hub_name = adapt_scheme_hub(procurement_type, title)

    rules: list[tuple[tuple[str, ...], str, list[tuple[str, str]]]] = [
        (
            ("防水",),
            "施工方案",
            [
                ("防水标书", "fangshui-biaoshu"),
                ("防水技术标", "fangshui-jishubiao"),
                ("屋面防水施工方案", "wumian-fangshui-shigong-fangan"),
            ],
        ),
        (
            ("员工福利商业保险", "商业保险"),
            "服务方案",
            [
                ("商业保险标书", "shangye-baoxian-biaoshu"),
                ("保险技术标", "baoxian-jishubiao"),
                ("商业保险服务方案", "shangye-baoxian-fuwu-fangan"),
            ],
        ),
        (
            ("意外伤害保险", "意外险"),
            "服务方案",
            [
                ("意外险标书", "yiwaixian-biaoshu"),
                ("保险技术标", "baoxian-jishubiao"),
                ("意外险服务方案", "yiwaixian-fuwu-fangan"),
            ],
        ),
        (
            ("营养科物资", "粮、油", "食材", "食堂"),
            "服务方案",
            [
                ("食材配送标书", "shicai-peisong-biaoshu"),
                ("粮油配送技术标", "liangyou-peisong-jishubiao"),
                ("食材配送服务方案", "shicai-peisong-fuwu-fangan"),
            ],
        ),
        (
            ("公路养护", "安全维护设施", "交安"),
            "施工方案",
            [
                ("公路养护标书", "gonglu-yanghu-biaoshu"),
                ("交安设施技术标", "jiaoan-sheshi-jishubiao"),
                ("公路养护施工方案", "gonglu-yanghu-shigong-fangan"),
            ],
        ),
        (
            ("监控", "安防"),
            "技术方案",
            [
                ("治安监控标书", "zhian-jiankong-biaoshu"),
                ("安防监控技术标", "anfang-jiankong-jishubiao"),
                ("安防监控技术方案", "anfang-jiankong-jishufangan"),
            ],
        ),
    ]

    for keywords, forced_hub, pairs in rules:
        if any(k in title for k in keywords):
            hub_meta = PRIMARY_SCHEME_HUBS[forced_hub]
            search_tags = [{"name": n, "slug": s, "kind": "topic"} for n, s in pairs]
            return {
                "primary_hub": hub_meta["name"],
                "primary_hub_slug": hub_meta["slug"],
                "search_tags": search_tags,
                "all_tags": [
                    {"name": hub_meta["name"], "slug": hub_meta["slug"], "kind": "hub"},
                    *search_tags,
                ][:MAX_TOTAL_TAGS_PER_CASE],
                "seo_title": f"{title}：{pairs[0][0]}/{pairs[-1][0]} AI实测对比 | BidBench",
                "seo_description": (
                    f"真实招标项目《{title}》公开盲抽与AI标书生成横评，聚焦"
                    f"{'、'.join(n for n, _ in pairs)}评分点覆盖、硬性要求核验与原始文档存档。"
                ),
            }

    hub_meta = PRIMARY_SCHEME_HUBS[hub_name]
    generic_stem = "工程" if hub_name == "施工方案" else ("项目" if hub_name == "服务方案" else "采购")
    fallback_pairs = [
        (f"{generic_stem}标书", make_ascii_slug(f"{generic_stem}标书")),
        (f"{generic_stem}技术标", make_ascii_slug(f"{generic_stem}技术标")),
    ]
    search_tags = [{"name": n, "slug": s, "kind": "topic"} for n, s in fallback_pairs]
    return {
        "primary_hub": hub_meta["name"],
        "primary_hub_slug": hub_meta["slug"],
        "search_tags": search_tags,
        "all_tags": [
            {"name": hub_meta["name"], "slug": hub_meta["slug"], "kind": "hub"},
            *search_tags,
        ][:MAX_TOTAL_TAGS_PER_CASE],
        "seo_title": f"{title}：{hub_meta['name']}AI实测对比 | BidBench",
        "seo_description": f"真实招标项目《{title}》公开盲抽与{hub_meta['name']}AI标书生成实测记录。",
    }


def build_tag_seo_profile(tag_name: str, tag_slug: str, is_hub: bool) -> dict[str, str]:
    """为每个 /tag/<slug>/ 聚合页生成符合投标人真实检索意图的标题、H1 与导语。"""
    if is_hub and tag_name in PRIMARY_SCHEME_HUBS:
        h = PRIMARY_SCHEME_HUBS[tag_name]
        return {
            "name": h["name"],
            "slug": h["slug"],
            "kind": "hub",
            "seo_title": h["seo_title"],
            "h1": h["h1"],
            "seo_description": h["seo_description"],
            "focus_points": h["focus_points"],
        }

    if tag_name.endswith(("施工方案", "服务方案", "技术方案", "施工组织设计")):
        seo_title = f"{tag_name}_AI标书生成真题实测对比与Word原件下载 | BidBench"
        h1 = f"{tag_name} AI 生成实测对比与真题原件库"
        desc = (
            f"整理真实招投标项目中的「{tag_name}」AI同台生成实测结果，"
            f"逐项对比主流AI标书软件在评分点覆盖、硬参数一致性上的真实得分，提供未改一字的Word原件下载。"
        )
    elif tag_name.endswith("技术标"):
        seo_title = f"{tag_name}怎么写？AI标书软件真题实测对比与范本下载 | BidBench"
        h1 = f"{tag_name} AI 生成实测对比与评分核验"
        desc = (
            f"基于公开招标文件实测主流AI标书工具编写「{tag_name}」的交付质量，"
            f"公开百分制九维度得分、具体扣分原文摘录与完整技术标Word下载。"
        )
    else:
        seo_title = f"{tag_name}AI生成软件对比_{tag_name}真题评测与Word下载 | BidBench"
        h1 = f"{tag_name} AI 生成实测对比与原件下载"
        desc = (
            f"汇集真实公开招标的「{tag_name}」同台盲测记录，"
            f"客观对比主流AI写标书软件的实际成稿水平、常见失分硬伤与原始标书文档。"
        )

    return {
        "name": tag_name,
        "slug": tag_slug,
        "kind": "topic",
        "seo_title": seo_title,
        "h1": h1,
        "seo_description": desc,
        "focus_points": "评分表逐项响应、采购需求硬约束核对、前后数据一致性与原件哈希验真",
    }
