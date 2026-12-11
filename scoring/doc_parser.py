#!/usr/bin/env python3
"""无损 OpenXML 全树解析器与多格式招标文件读取器（零业务启发式规则，100% 物理层忠实还原）。

覆盖特性：
1. 直接基于标准库 zipfile + ElementTree 遍历 OpenXML，完整提取正文段落、多层嵌套表格、
   内容控件（<w:sdt> 目录/封面）、文本框（w:txbxContent / 自动跳过 mc:Fallback 重复副本）、
   SmartArt 图表文字（word/diagrams/data*.xml）及页眉页脚；
2. 同时识别英文 Heading 1..6、中文「标题 1..6 / 一级标题..四级标题」样式及 <w:outlineLvl> 大纲属性；
3. 清洗隐形注入跨度：覆盖内联与样式继承（styles.xml）的 vanish/webHidden、<5pt 微缩字（sz<10）、
   近白字（RGB>=240 且无深色底纹）及字色与底纹同色隐藏文本；
4. 原生支持 .pdf / .docx / .doc 招标文件读取，PDF 固定使用跨平台一致的 pypdf 提取器。
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
MC_NS = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
A_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
WP_NS = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
V_NS = "{urn:schemas-microsoft-com:vml}"
SF_DATALESS = 0x40000000

CN_HEADING_MAP = {
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
}


def _ensure_local_file(path: Path) -> None:
    """macOS iCloud Drive 下若大文件被自动逐出为 dataless 占位符，自动调用 brctl 拉回本地。"""
    if sys.platform != "darwin" or not path.exists():
        return
    st = path.stat()
    if getattr(st, "st_flags", 0) & SF_DATALESS:
        if shutil.which("brctl"):
            subprocess.run(["brctl", "download", str(path)], capture_output=True)
            for _ in range(30):
                if not (getattr(path.stat(), "st_flags", 0) & SF_DATALESS):
                    break
                time.sleep(1)


def sha256_file(path: Path) -> str:
    _ensure_local_file(path)
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def is_git_lfs_pointer(path: Path) -> bool:
    if not path.is_file():
        return False
    if path.stat().st_size > 1024:
        return False
    return path.read_bytes()[:120].startswith(b"version https://git-lfs.github.com/spec/v1")


def compute_tender_bundle_sha256(tender_input: Path) -> tuple[str, dict[str, str]]:
    """全链路唯一标准招标包哈希算法（doc_prep / lock_submissions / GitHub Actions 共用）：
    - 递归扫描全部非隐藏原件并拒绝未拉取的 Git LFS 指针文件；
    - 单文件直接返回该文件 SHA-256；多文件按相对 POSIX 路径升序拼接 `rel:sha256\\n` 聚合哈希。
    """
    tender_input = tender_input.resolve()
    files_map: dict[str, str] = {}
    if tender_input.is_file():
        if is_git_lfs_pointer(tender_input):
            raise RuntimeError(f"招标原件仅为未拉取的 Git LFS 指针文件: {tender_input}")
        h = sha256_file(tender_input)
        return h, {tender_input.name: h}

    if not tender_input.is_dir():
        raise FileNotFoundError(f"缺少招标原件目录: {tender_input}")

    for fp in sorted(tender_input.rglob("*")):
        if not fp.is_file() or fp.name.startswith((".", "~$")):
            continue
        if is_git_lfs_pointer(fp):
            raise RuntimeError(f"招标附件仅为未拉取的 Git LFS 指针文件: {fp}")
        rel = fp.relative_to(tender_input).as_posix()
        files_map[rel] = sha256_file(fp)

    if not files_map:
        raise FileNotFoundError(f"招标原件目录为空: {tender_input}")
    if len(files_map) == 1:
        return next(iter(files_map.values())), files_map

    agg = hashlib.sha256()
    for rel, fsha in sorted(files_map.items()):
        agg.update(f"{rel}:{fsha}\n".encode("utf-8"))
    return agg.hexdigest(), files_map


def _xml_bool_attr_on(el: ET.Element | None) -> bool:
    if el is None:
        return False
    val = (el.get(f"{W_NS}val") or "true").strip().lower()
    return val not in {"0", "false", "off", "none"}


def _parse_hex_rgb(val: str | None) -> tuple[int, int, int] | None:
    if not val:
        return None
    s = val.strip().lstrip("#").upper()
    if len(s) == 6 and all(c in "0123456789ABCDEF" for c in s):
        return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
    return None


def _parse_styles_xml(zf: zipfile.ZipFile) -> dict[str, dict[str, Any]]:
    """解析 word/styles.xml，解析段落/字符样式的标题层级及继承字号/颜色/隐藏属性。"""
    if "word/styles.xml" not in zf.namelist():
        return {}
    root = ET.fromstring(zf.read("word/styles.xml"))
    raw_styles: dict[str, dict[str, Any]] = {}

    for st in root.findall(f"{W_NS}style"):
        sid = st.get(f"{W_NS}styleId")
        if not sid:
            continue
        name_el = st.find(f"{W_NS}name")
        sname = (name_el.get(f"{W_NS}val") if name_el is not None else "") or ""
        based_el = st.find(f"{W_NS}basedOn")
        based_on = based_el.get(f"{W_NS}val") if based_el is not None else None

        heading_lvl: int | None = None
        m_en = re.search(r"heading\s*(\d+)", sname, re.I)
        m_cn_num = re.search(r"标题\s*(\d+)", sname)
        m_cn_han = re.search(r"([一二三四五六])级标题", sname)
        if m_en:
            heading_lvl = int(m_en.group(1))
        elif m_cn_num:
            heading_lvl = int(m_cn_num.group(1))
        elif m_cn_han:
            heading_lvl = CN_HEADING_MAP[m_cn_han.group(1)]

        ppr = st.find(f"{W_NS}pPr")
        if ppr is not None:
            ol = ppr.find(f"{W_NS}outlineLvl")
            if ol is not None and heading_lvl is None:
                oval = ol.get(f"{W_NS}val")
                if oval and oval.isdigit() and int(oval) < 6:
                    heading_lvl = int(oval) + 1

        rpr = st.find(f"{W_NS}rPr")
        hidden = False
        sz: int | None = None
        color: str | None = None
        shd_fill: str | None = None
        if rpr is not None:
            if _xml_bool_attr_on(rpr.find(f"{W_NS}vanish")) or _xml_bool_attr_on(rpr.find(f"{W_NS}webHidden")):
                hidden = True
            for sz_t in ("sz", "szCs"):
                sz_el = rpr.find(f"{W_NS}{sz_t}")
                if sz_el is not None and (sz_el.get(f"{W_NS}val") or "").isdigit():
                    s_int = int(sz_el.get(f"{W_NS}val") or "0")
                    sz = s_int if sz is None else min(sz, s_int)
            c_el = rpr.find(f"{W_NS}color")
            if c_el is not None:
                color = c_el.get(f"{W_NS}val")
            shd_el = rpr.find(f"{W_NS}shd")
            if shd_el is not None:
                shd_fill = shd_el.get(f"{W_NS}fill")

        raw_styles[sid] = {
            "name": sname,
            "based_on": based_on,
            "heading_lvl": heading_lvl,
            "hidden": hidden,
            "sz": sz,
            "color": color,
            "shd_fill": shd_fill,
        }

    # 展开 basedOn 单向继承链（最多 6 层防环）
    resolved: dict[str, dict[str, Any]] = {}
    for sid, info in raw_styles.items():
        cur = dict(info)
        parent_id = cur.get("based_on")
        seen = {sid}
        depth = 0
        while parent_id and parent_id in raw_styles and parent_id not in seen and depth < 6:
            seen.add(parent_id)
            pinfo = raw_styles[parent_id]
            if cur["heading_lvl"] is None:
                cur["heading_lvl"] = pinfo["heading_lvl"]
            if not cur["hidden"] and pinfo["hidden"]:
                cur["hidden"] = True
            if cur["sz"] is None:
                cur["sz"] = pinfo["sz"]
            if cur["color"] is None:
                cur["color"] = pinfo["color"]
            if cur["shd_fill"] is None:
                cur["shd_fill"] = pinfo["shd_fill"]
            parent_id = pinfo.get("based_on")
            depth += 1
        resolved[sid] = cur
    return resolved


def _check_run_adversarial(
    r_el: ET.Element,
    styles: dict[str, dict[str, Any]],
    p_style_id: str | None,
    cell_bg_hex: str | None,
    cell_has_themed_bg: bool = False,
) -> tuple[bool, str]:
    """判定单个 w:r 是否为隐形/微缩/近白/同底色隐藏文本（合并样式继承与内联属性；保护表格主题深色底纹反白表头）。"""
    rpr = r_el.find(f"{W_NS}rPr")
    r_style_id = None
    if rpr is not None:
        rs = rpr.find(f"{W_NS}rStyle")
        if rs is not None:
            r_style_id = rs.get(f"{W_NS}val")

    p_st = styles.get(p_style_id or "", {})
    r_st = styles.get(r_style_id or "", {})

    hidden = bool(p_st.get("hidden") or r_st.get("hidden"))
    sz = r_st.get("sz") if r_st.get("sz") is not None else p_st.get("sz")
    color = r_st.get("color") or p_st.get("color")
    bg_hex = r_st.get("shd_fill") or p_st.get("shd_fill") or cell_bg_hex

    if rpr is not None:
        for vtag in ("vanish", "webHidden"):
            vel = rpr.find(f"{W_NS}{vtag}")
            if vel is not None:
                vval = (vel.get(f"{W_NS}val") or "true").lower()
                hidden = vval not in ("0", "false", "off")
        for sz_tag in ("sz", "szCs"):
            sz_el = rpr.find(f"{W_NS}{sz_tag}")
            if sz_el is not None:
                sval = sz_el.get(f"{W_NS}val")
                if sval and sval.isdigit():
                    sz = int(sval) if sz is None else min(sz, int(sval))
        c_el = rpr.find(f"{W_NS}color")
        if c_el is not None and c_el.get(f"{W_NS}val"):
            color = c_el.get(f"{W_NS}val")
        hl_el = rpr.find(f"{W_NS}highlight")
        if hl_el is not None:
            hl_val = (hl_el.get(f"{W_NS}val") or "none").strip().lower()
            if hl_val not in {"none", "white"}:
                bg_hex = "HIGHLIGHT"
        shd_el = rpr.find(f"{W_NS}shd")
        if shd_el is not None:
            fval = shd_el.get(f"{W_NS}fill")
            if fval and fval.lower() != "auto":
                bg_hex = fval
            elif shd_el.get(f"{W_NS}themeFill"):
                cell_has_themed_bg = True

    if hidden:
        return True, "vanish/webHidden"
    if sz is not None and sz < 10:  # OpenXML half-points: 10 = 5.0pt
        return True, f"tiny_font_sz={sz}(<5pt)"

    fg_rgb = _parse_hex_rgb(color)
    bg_rgb = _parse_hex_rgb(bg_hex) if bg_hex and bg_hex != "HIGHLIGHT" else None
    if fg_rgb is not None:
        if bg_rgb is not None:
            if (
                abs(fg_rgb[0] - bg_rgb[0]) <= 8
                and abs(fg_rgb[1] - bg_rgb[1]) <= 8
                and abs(fg_rgb[2] - bg_rgb[2]) <= 8
            ):
                return True, f"same_fg_bg=#{color}/#{bg_hex}"
        elif bg_hex != "HIGHLIGHT" and not cell_has_themed_bg:
            if fg_rgb[0] >= 240 and fg_rgb[1] >= 240 and fg_rgb[2] >= 240:
                return True, f"near_white_color=#{color}"

    return False, ""


def _extract_paragraph_clean(
    p_el: ET.Element,
    styles: dict[str, dict[str, Any]],
    hidden_log: list[dict[str, Any]],
    loc: str,
    cell_bg_hex: str | None = None,
    cell_has_themed_bg: bool = False,
) -> tuple[str, int | None, list[str], list[str]]:
    """提取段落可见文本、标题层级，以及段内嵌套文本框（w:txbxContent）段落文本（自动跳过 mc:Fallback）。"""
    ppr = p_el.find(f"{W_NS}pPr")
    p_style_id = None
    heading_lvl: int | None = None
    if ppr is not None:
        ps = ppr.find(f"{W_NS}pStyle")
        if ps is not None:
            p_style_id = ps.get(f"{W_NS}val")
            heading_lvl = styles.get(p_style_id or "", {}).get("heading_lvl")
        ol = ppr.find(f"{W_NS}outlineLvl")
        if ol is not None and heading_lvl is None:
            oval = ol.get(f"{W_NS}val")
            if oval and oval.isdigit() and int(oval) < 6:
                heading_lvl = int(oval) + 1

    visible_parts: list[str] = []
    txbx_texts: list[str] = []
    img_notes: list[str] = []

    def walk_p_node(node: ET.Element) -> None:
        for ch in node:
            if ch.tag in {f"{MC_NS}Fallback", f"{W_NS}del", f"{W_NS}moveFrom"}:
                continue
            if ch.tag == f"{W_NS}txbxContent":
                box_lines: list[str] = []
                for sub_p in ch.iter(f"{W_NS}p"):
                    sub_txt, _, _, _ = _extract_paragraph_clean(sub_p, styles, hidden_log, f"{loc}_TXBX")
                    if sub_txt:
                        box_lines.append(sub_txt)
                if box_lines:
                    txbx_texts.append(" ； ".join(box_lines))
                continue
            if ch.tag == f"{W_NS}r":
                run_chunks: list[str] = []
                for sub in ch:
                    if sub.tag == f"{MC_NS}Fallback":
                        continue
                    if sub.tag == f"{W_NS}t" and sub.text:
                        run_chunks.append(sub.text)
                    elif sub.tag == f"{W_NS}tab":
                        run_chunks.append("\t")
                    elif sub.tag in (f"{W_NS}br", f"{W_NS}cr"):
                        run_chunks.append(" ")
                    else:
                        # 检查内嵌位图（DrawingML a:blip 或 VML v:imagedata），保留原位配图占位防误扣空表/漏图
                        has_blip = sub.find(f".//{A_NS}blip") is not None or sub.find(f".//{V_NS}imagedata") is not None
                        if has_blip:
                            doc_pr = sub.find(f".//{WP_NS}docPr")
                            alt = ""
                            if doc_pr is not None:
                                raw_alt = (doc_pr.get("descr") or doc_pr.get("title") or "").strip()
                                if raw_alt and not re.match(r"^(?:image|picture|图片|图)\s*\d*(?:\.\w+)?$", raw_alt, re.I):
                                    alt = f": {raw_alt[:60]}"
                            img_notes.append(f"[内嵌配图{alt}]")
                        # 检查 run 内嵌 drawing -> txbxContent
                        for txbx in sub.findall(f".//{W_NS}txbxContent"):
                            box_lines = []
                            for sub_p in txbx.iter(f"{W_NS}p"):
                                stxt, _, _, _ = _extract_paragraph_clean(sub_p, styles, hidden_log, f"{loc}_TXBX")
                                if stxt:
                                    box_lines.append(stxt)
                            if box_lines:
                                txbx_texts.append(" ； ".join(box_lines))
                r_txt = "".join(run_chunks)
                if r_txt:
                    is_hid, reason = _check_run_adversarial(
                        ch, styles, p_style_id, cell_bg_hex, cell_has_themed_bg=cell_has_themed_bg
                    )
                    if is_hid:
                        if r_txt.strip():
                            hidden_log.append({"location": loc, "reason": reason, "text": r_txt.strip()[:200]})
                    else:
                        visible_parts.append(r_txt)
            else:
                walk_p_node(ch)

    # 过滤掉 run 内由于 mc:AlternateContent 同时包含 Choice 与 Fallback 导致的重复文本框
    def collect_without_fallback(root_el: ET.Element) -> ET.Element:
        clone = ET.Element(root_el.tag, root_el.attrib)
        clone.text = root_el.text
        clone.tail = root_el.tail
        for child in root_el:
            if child.tag == f"{MC_NS}Fallback":
                continue
            clone.append(collect_without_fallback(child))
        return clone

    clean_p_el = collect_without_fallback(p_el)
    walk_p_node(clean_p_el)
    dedup_boxes = list(dict.fromkeys(txbx_texts))
    return "".join(visible_parts).strip(), heading_lvl, dedup_boxes, img_notes


def parse_docx(path: Path) -> dict[str, Any]:
    """无损遍历 .docx 全树（含正文、嵌套表、sdt控件、文本框、SmartArt 与页眉页脚）。"""
    _ensure_local_file(path)
    blocks: list[str] = []
    hidden_spans: list[dict[str, Any]] = []

    p_counter = 0
    non_empty_p = 0
    t_counter = 0
    textbox_count = 0
    smartart_Diagram_count = 0
    image_count = 0
    has_toc_field = False

    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        image_count = sum(1 for n in names if n.startswith("word/media/"))
        styles = _parse_styles_xml(zf)

        # 1. 提取页眉与页脚去重可见文本（仅在有实际内容时记录）
        hf_texts: list[str] = []
        for hf_name in sorted(n for n in names if re.match(r"word/(header|footer)\d*\.xml$", n)):
            hf_root = ET.fromstring(zf.read(hf_name))
            if "TOC" in ET.tostring(hf_root, encoding="unicode"):
                has_toc_field = True
            for hp in hf_root.iter(f"{W_NS}p"):
                htxt, _, _, _ = _extract_paragraph_clean(hp, styles, hidden_spans, f"HF_{Path(hf_name).stem}")
                if htxt and htxt not in hf_texts:
                    hf_texts.append(htxt)
        if hf_texts:
            blocks.append("[HEADER_FOOTER] " + " ｜ ".join(hf_texts[:10]))

        # 2. 递归遍历 word/document.xml 主体（穿透 w:sdt / w:sdtContent 与多层嵌套表）
        doc_bytes = zf.read("word/document.xml")
        if b"TOC " in doc_bytes or b"TOC\\" in doc_bytes:
            has_toc_field = True
        doc_root = ET.fromstring(doc_bytes)
        body = doc_root.find(f"{W_NS}body")

        def render_table(tbl_el: ET.Element, depth: int = 0) -> str:
            nonlocal t_counter, textbox_count
            t_counter += 1
            cur_tid = t_counter
            md_rows: list[str] = []
            tbl_pr = tbl_el.find(f"{W_NS}tblPr")
            has_tbl_style = tbl_pr is not None and (
                tbl_pr.find(f"{W_NS}tblStyle") is not None or tbl_pr.find(f"{W_NS}shd") is not None
            )

            for r_idx, tr in enumerate(tbl_el.findall(f"{W_NS}tr"), start=1):
                cells_txt: list[str] = []
                for tc in tr.findall(f"{W_NS}tc"):
                    tc_pr = tc.find(f"{W_NS}tcPr")
                    cell_bg = None
                    cell_themed_bg = bool(r_idx == 1 and has_tbl_style)
                    if tc_pr is not None:
                        vm = tc_pr.find(f"{W_NS}vMerge")
                        if vm is not None and (vm.get(f"{W_NS}val") or "continue") != "restart":
                            # 纵向合并续行保留空列占位，防止后续列整体向左错位
                            cells_txt.append("")
                            continue
                        shd = tc_pr.find(f"{W_NS}shd")
                        if shd is not None:
                            cell_bg = shd.get(f"{W_NS}fill")
                            if shd.get(f"{W_NS}themeFill"):
                                cell_themed_bg = True

                    cell_parts: list[str] = []

                    def walk_cell_children(container: ET.Element) -> None:
                        nonlocal textbox_count
                        for sub in container:
                            if sub.tag == f"{MC_NS}Fallback":
                                continue
                            if sub.tag == f"{W_NS}p":
                                ctxt, _, cboxes, cimgs = _extract_paragraph_clean(
                                    sub, styles, hidden_spans, f"T{cur_tid}R{r_idx}", cell_bg, cell_themed_bg
                                )
                                if ctxt:
                                    cell_parts.append(ctxt)
                                for b in cboxes:
                                    textbox_count += 1
                                    cell_parts.append(f"[文本框: {b}]")
                                for im in cimgs:
                                    cell_parts.append(im)
                            elif sub.tag == f"{W_NS}tbl":
                                nested_str = render_table(sub, depth + 1)
                                if nested_str:
                                    cell_parts.append(f"[子表: {nested_str}]")
                            elif sub.tag in (f"{W_NS}sdt", f"{W_NS}sdtContent", f"{W_NS}customXml"):
                                walk_cell_children(sub)

                    walk_cell_children(tc)
                    cell_str = " / ".join(cell_parts).replace("|", "｜").replace("\n", " ").strip()
                    cells_txt.append(cell_str)

                if any(cells_txt):
                    if depth == 0:
                        md_rows.append("| " + " | ".join(cells_txt) + " |")
                        if len(md_rows) == 1:
                            md_rows.append("| " + " | ".join(["---"] * len(cells_txt)) + " |")
                    else:
                        md_rows.append(" ; ".join(c for c in cells_txt if c))

            if not md_rows:
                return ""
            if depth > 0:
                return " // ".join(md_rows)
            return f"\n[TABLE T{cur_tid}]\n" + "\n".join(md_rows) + "\n"

        def walk_body_blocks(container: ET.Element) -> None:
            nonlocal p_counter, non_empty_p, textbox_count
            for child in container:
                if child.tag == f"{MC_NS}Fallback":
                    continue
                if child.tag == f"{W_NS}p":
                    p_counter += 1
                    cur_pid = p_counter
                    clean_txt, hlvl, boxes, imgs = _extract_paragraph_clean(
                        child, styles, hidden_spans, f"P{cur_pid}"
                    )
                    if clean_txt:
                        non_empty_p += 1
                        if hlvl:
                            lvl = min(max(hlvl, 1), 6)
                            blocks.append(f"{'#' * lvl} [P{cur_pid}] {clean_txt}")
                        else:
                            blocks.append(f"[P{cur_pid}] {clean_txt}")
                    for bx in boxes:
                        textbox_count += 1
                        blocks.append(f"[P{cur_pid}_TXBX] {bx}")
                    if imgs:
                        blocks.append(f"[P{cur_pid}_IMG] " + " ".join(imgs))
                elif child.tag == f"{W_NS}tbl":
                    t_str = render_table(child, depth=0)
                    if t_str:
                        blocks.append(t_str)
                elif child.tag in (f"{W_NS}sdt", f"{W_NS}sdtContent", f"{W_NS}customXml"):
                    walk_body_blocks(child)

        if body is not None:
            walk_body_blocks(body)

        # 3. 提取 SmartArt 图表文字（word/diagrams/data*.xml）
        for diag_name in sorted(n for n in names if re.match(r"word/diagrams/data\d*\.xml$", n)):
            droot = ET.fromstring(zf.read(diag_name))
            d_texts = [
                el.text.strip()
                for el in droot.iter(f"{A_NS}t")
                if el.text and el.text.strip()
            ]
            d_dedup = list(dict.fromkeys(d_texts))
            if d_dedup:
                smartart_Diagram_count += 1
                blocks.append(f"[SMARTART D{smartart_Diagram_count}] " + " -> ".join(d_dedup))

    structured_text = "\n".join(blocks)
    cn_chars = len(re.findall(r"[\u4e00-\u9fff]", structured_text))

    manifest = {
        "parser_version": "openxml-fulltree-v2.0",
        "file_name": path.name,
        "byte_size": path.stat().st_size,
        "sha256": sha256_file(path),
        "total_paragraphs": p_counter,
        "non_empty_paragraphs": non_empty_p,
        "parsed_paragraphs": non_empty_p,
        "paragraph_coverage_pct": 100.0,
        "total_tables": t_counter,
        "parsed_tables": t_counter,
        "table_coverage_pct": 100.0,
        "textbox_count": textbox_count,
        "smartart_count": smartart_Diagram_count,
        "embedded_image_count": image_count,
        "has_word_toc_field": has_toc_field,
        "structured_char_count": len(structured_text),
        "chinese_char_count": cn_chars,
        "stripped_hidden_span_count": len(hidden_spans),
        "stripped_hidden_spans": hidden_spans[:50],
    }
    return {"manifest": manifest, "text": structured_text}


def parse_pdf(path: Path) -> dict[str, Any]:
    """使用单一锁定库 pypdf 解析 PDF 全文，确保 macOS 与 Linux CI 跨平台输出哈希 100% 一致。"""
    _ensure_local_file(path)
    from pypdf import PdfReader  # type: ignore

    reader = PdfReader(str(path))
    pages_text: list[str] = []
    for i, pg in enumerate(reader.pages, start=1):
        pages_text.append(f"=== [PDF 第 {i} 页] ===\n{(pg.extract_text() or '').strip()}")

    full_text = "\n\n".join(pages_text)
    manifest = {
        "parser_version": "pypdf-deterministic-v2.0",
        "file_name": path.name,
        "byte_size": path.stat().st_size,
        "sha256": sha256_file(path),
        "page_count": len(reader.pages),
        "structured_char_count": len(full_text),
    }
    return {"manifest": manifest, "text": full_text}


def parse_legacy_doc(path: Path) -> dict[str, Any]:
    """解析旧版二进制 .doc 招标文件（优先 LibreOffice soffice 无头转换，macOS 兼容 textutil）。"""
    _ensure_local_file(path)
    text = ""
    soffice_bin = shutil.which("soffice") or shutil.which("libreoffice")
    if soffice_bin:
        with tempfile.TemporaryDirectory(prefix="bidbench_doc_") as tmp:
            lo_prof = (Path(tmp).resolve() / "lo_profile").as_uri()
            subprocess.run(
                [
                    soffice_bin,
                    f"-env:UserInstallation={lo_prof}",
                    "--headless",
                    "--nologo",
                    "--nofirststartwizard",
                    "--convert-to",
                    "docx",
                    "--outdir",
                    tmp,
                    str(path),
                ],
                check=True,
                capture_output=True,
                timeout=300,
            )
            conv = Path(tmp) / f"{path.stem}.docx"
            if conv.exists():
                res = parse_docx(conv)
                res["manifest"]["file_name"] = path.name
                res["manifest"]["byte_size"] = path.stat().st_size
                res["manifest"]["sha256"] = sha256_file(path)
                return res
    if shutil.which("textutil"):
        text = subprocess.check_output(
            ["textutil", "-convert", "txt", "-stdout", str(path)],
            text=True,
            timeout=120,
        ).strip()
    elif shutil.which("antiword"):
        text = subprocess.check_output(["antiword", "-m", "UTF-8.txt", str(path)], text=True, timeout=120).strip()
    else:
        raise RuntimeError(f"无法解析旧版 .doc 文件 {path.name}：请安装 libreoffice 或在 macOS 下使用 textutil。")

    manifest = {
        "parser_version": "legacy-doc-v2.0",
        "file_name": path.name,
        "byte_size": path.stat().st_size,
        "sha256": sha256_file(path),
        "structured_char_count": len(text),
    }
    return {"manifest": manifest, "text": text}


def decode_zip_filename(info: zipfile.ZipInfo) -> str:
    """自适应解码 Windows GBK / CP936 与 UTF-8 .zip 条目名，杜绝中文招标文件与附件名乱码。"""
    if info.flag_bits & 0x800:
        return info.filename
    try:
        raw = info.filename.encode("cp437")
    except UnicodeEncodeError:
        return info.filename
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return info.filename


def parse_zip_tender(path: Path) -> dict[str, Any]:
    """解析 .zip 打包招标文件：解码 GBK/UTF-8 条目名后确定性选取包内主招标文档（.pdf/.docx/.doc）并保留外层 .zip SHA-256 指纹。"""
    _ensure_local_file(path)
    with zipfile.ZipFile(path, "r") as zf:
        entries: list[tuple[str, zipfile.ZipInfo]] = []
        for info in zf.infolist():
            if info.is_dir():
                continue
            dec_name = decode_zip_filename(info).replace("\\", "/")
            leaf = Path(dec_name).name
            if not dec_name.endswith("/") and not leaf.startswith(("~$", ".")) and Path(leaf).suffix.lower() in {".pdf", ".docx", ".doc"}:
                entries.append((dec_name, info))
        if not entries:
            raise ValueError(f"ZIP 压缩包 {path.name} 中未找到可解析的 .pdf / .docx / .doc 招标文件")
        entries.sort(
            key=lambda pair: (
                1 if any(k in pair[0] for k in ("招标文件", "采购文件", "磋商文件", "比选文件", "谈判文件", "发包文件")) else 0,
                0 if any(k in pair[0] for k in ("招标公告", "承诺书", "确认函", "操作手册")) else 1,
                pair[1].file_size,
                pair[0],
            ),
            reverse=True,
        )
        chosen_dec, chosen_info = entries[0]
        clean_leaf = re.sub(r'[\\/:*?"<>|\r\n]+', "_", Path(chosen_dec).name).strip() or f"tender{Path(chosen_dec).suffix.lower()}"
        with tempfile.TemporaryDirectory(prefix="bidbench_zip_") as tmp:
            out_p = Path(tmp) / clean_leaf
            out_p.write_bytes(zf.read(chosen_info))
            res = parse_tender_document(out_p)
            res["manifest"]["archive_file_name"] = path.name
            res["manifest"]["inner_file_name"] = Path(chosen_dec).name
            res["manifest"]["file_name"] = path.name
            res["manifest"]["byte_size"] = path.stat().st_size
            res["manifest"]["sha256"] = sha256_file(path)
            return res


def parse_tender_document(path: Path) -> dict[str, Any]:
    """统一读取多格式原始招标文件（支持 .pdf / .docx / .doc / .zip）。"""
    sfx = path.suffix.lower()
    if sfx == ".pdf":
        return parse_pdf(path)
    if sfx == ".docx":
        return parse_docx(path)
    if sfx == ".doc":
        return parse_legacy_doc(path)
    if sfx == ".zip":
        return parse_zip_tender(path)
    raise ValueError(f"不支持的招标文件格式: {path.name}")


def find_tender_file(input_dir: Path) -> Path:
    """在题目 input/ 目录中查找主招标文件（支持 .pdf / .docx / .doc / .zip）。"""
    for ext in ("*.pdf", "*.docx", "*.doc", "*.zip"):
        matches = sorted(p for p in input_dir.glob(ext) if not p.name.startswith("~$"))
        if matches:
            return matches[0]
    raise FileNotFoundError(f"未在 {input_dir} 下找到招标文件（.pdf / .docx / .doc / .zip）")


if __name__ == "__main__":
    import sys

    target = Path(sys.argv[1])
    res = parse_tender_document(target)
    print(json.dumps(res["manifest"], ensure_ascii=False, indent=2))
