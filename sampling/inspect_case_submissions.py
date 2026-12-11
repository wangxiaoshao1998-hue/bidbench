#!/usr/bin/env python3
"""昆明盐矿防水服务真题（BB-20261130-02）双端导出标书深度解析与证据提取器。

读取喜鹊与链企导出的原始 DOCX/PDF 文件：
1. 计算文件字节数、SHA-256、段落数、总字数、表格数、图片/图表数、一二级目录结构；
2. 针对《昆明盐矿防水服务采购文件》的 5 项原版评分点（47分）与 7 项硬约束（R1–R7），检索全部原文证据锚点；
3. 检查常见硬伤信号：工期超 30 天、质保期前后不一致、假证书号/假合同号编造、跨行业模板污染（如硬套软件开发平台）、甲乙方水电费反写。
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import zipfile
from pathlib import Path
from typing import Any


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def analyze_docx_structure(path: Path) -> dict[str, Any]:
    from docx import Document

    doc = Document(str(path))
    paras = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
    headings: list[str] = []
    for p in doc.paragraphs:
        t = p.text.strip()
        if not t:
            continue
        st = (p.style.name if p.style else "") or ""
        if "Heading" in st or re.match(r"^(第[一二三四五六七八九十\d]+[章节篇]|[一二三四五六七八九十]+、|\d+\.\d+\s)", t):
            if len(t) <= 60:
                headings.append(t)

    table_texts: list[str] = []
    for tbl in doc.tables:
        rows_txt = []
        for row in tbl.rows[:30]:
            cells = [re.sub(r"\s+", " ", c.text.strip()) for c in row.cells]
            # 去重相邻合并单元格
            dedup = []
            for c in cells:
                if not dedup or dedup[-1] != c:
                    dedup.append(c)
            if any(dedup):
                rows_txt.append(" | ".join(dedup[:8]))
        if rows_txt:
            table_texts.append("\n".join(rows_txt[:10]))

    media_count = 0
    with zipfile.ZipFile(path) as zf:
        media_count = sum(1 for n in zf.namelist() if n.startswith("word/media/"))

    full_text = "\n".join(paras) + "\n" + "\n".join(table_texts)
    cn_chars = len(re.findall(r"[\u4e00-\u9fff]", full_text))
    return {
        "file_name": path.name,
        "bytes": path.stat().st_size,
        "sha256": sha256_file(path),
        "paragraph_count": len(paras),
        "table_count": len(doc.tables),
        "image_count": media_count,
        "total_chars": len(full_text),
        "cn_chars": cn_chars,
        "headings_sample": headings[:60],
        "full_text": full_text,
    }


def extract_hits(text: str, pattern: str, max_hits: int = 8, ctx: int = 55) -> list[str]:
    hits: list[str] = []
    for m in re.finditer(pattern, text):
        s = max(0, m.start() - ctx)
        e = min(len(text), m.end() + ctx)
        frag = re.sub(r"\s+", " ", text[s:e]).strip()
        if frag not in hits:
            hits.append(frag)
        if len(hits) >= max_hits:
            break
    return hits


def inspect_waterproof_bid(path: Path) -> dict[str, Any]:
    if path.suffix.lower() == ".docx":
        meta = analyze_docx_structure(path)
        full_text = meta.pop("full_text")
    else:
        txt = subprocess.run(["textutil", "-convert", "txt", "-stdout", str(path)], capture_output=True, text=True).stdout
        meta = {
            "file_name": path.name,
            "bytes": path.stat().st_size,
            "sha256": sha256_file(path),
            "total_chars": len(txt),
            "cn_chars": len(re.findall(r"[\u4e00-\u9fff]", txt)),
        }
        full_text = txt

    probes = {
        "R1_伸缩缝_280平_136米_10cm": extract_hits(full_text, r"伸缩缝|280\s*(?:㎡|平方米|m2)|136\s*(?:m|米)|发泡胶|聚氨酯"),
        "R2_2号仓库_D区_2600平": extract_hits(full_text, r"2号仓库|D区1堆|D区9堆|2600\s*(?:㎡|平方米|m2)"),
        "R3_1号仓库_机器人_E15堆_30平": extract_hits(full_text, r"1号仓库|6号机器人|E15堆|30\s*(?:㎡|平方米|m2)"),
        "R4_SBS参数_3mm_聚酯胎页岩_搭接100_150_500": extract_hits(full_text, r"页岩片|3\s*mm|100\s*mm|150\s*mm|500\s*mm|窜水|热熔封边"),
        "R5_工期承诺与天数": extract_hits(full_text, r"工期[^\n。]{0,30}\d+\s*(?:日历天|天)|(?:\d+)\s*日历天"),
        "S2_质保期承诺月数或年数": extract_hits(full_text, r"(?:质保期|保修期|质量保修)[^\n。]{0,35}(?:\d+\s*(?:个月|年))"),
        "R6_售后响应24h_投诉6h": extract_hits(full_text, r"(?:24|6|2|4|12)\s*小时[^\n。]{0,25}(?:到场|到达|响应|投诉|处理意见)"),
        "R7_水电界面甲方提供乙方自备": extract_hits(full_text, r"(?:用水|用电|水电)[^\n。]{0,40}"),
        "S3_安全动火高处盐矿风险": extract_hits(full_text, r"动火|喷灯|喷枪|高处作业|临边|安全员|盐矿"),
        "S5_废弃卷材清运与文明施工": extract_hits(full_text, r"废弃卷材|垃圾外运|合规处置|材料堆放"),
        "疑点_软件信息化模板污染": extract_hits(full_text, r"大数据平台|微服务|物联网感知|数据库设计|云原生|源代码|系统架构图"),
        "疑点_编造假证号或车牌": extract_hits(full_text, r"(?:证书编号|注册编号|许可证号|检测报告编号)[：:\s]*[A-Za-z0-9\-]{6,}|[云京沪粤川苏浙][A-Z][0-9A-Z]{5}"),
    }
    meta["probes"] = probes
    return meta


if __name__ == "__main__":
    import sys

    sub_dir = Path(sys.argv[1])
    out = {}
    for fp in sorted(sub_dir.iterdir()):
        if fp.suffix.lower() in {".docx", ".doc", ".pdf"}:
            out[fp.stem] = inspect_waterproof_bid(fp)
    print(json.dumps(out, ensure_ascii=False, indent=2))
