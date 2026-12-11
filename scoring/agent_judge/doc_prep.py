#!/usr/bin/env python3
"""BidBench v2 物理级无痕脱敏、反注入与全附件可视化预处理引擎（doc_prep.py）。

蓝军对抗加固特性：
1. 全量招标包解析：支持 input/ 目录多文件与 Windows GBK 编码 .zip 自适应解压，将主招标文件、
   澄清/更正公告及全部技术附件统一转写渲染为高清页图（pages/）与逐页文本（tender_pages.md）；
2. OpenXML AST 级深度清洗：
   - 自动切除文档开头跨段落 AI 平台《免责声明 / 重要提示》页（消除免责页明牌指纹与法务废标误判）；
   - 在转 PDF 前物理剔除隐藏（vanish/webHidden）、<5pt 微缩字、白底近白字及同色伪装跨度（阻断白字 Prompt Injection 在 PDF 文本提取中复活）；
   - 不穿透嵌套 <w:txbxContent> 吞字，保留段内换行 <w:br/>；
   - 全覆盖清洗正文、页眉页脚、SmartArt、原生图表（chart*.xml）、VML 艺术字水印（v:textpath/@string）、图片描述属性及 .rels 外链；
   - 将 core.xml / app.xml 归一化为统一标准模板，彻底抹除 Normal.dot / POI / WPS / BOM 生成器指纹；
3. 零身份印记产物：沙盒内固定输出中性文件名 submission.docx / submission.pdf 与 `[参评标书 第 X 页]`，
   media_index.json 剥离 orig_zip_entry，manifest 移出沙盒目录，确保下游任意重赋盲号 100% 不可关联；
4. 目录相对偏移与单调性校准：自动识别长目录结束页、取消 120 条截断，区分排版引擎重分页统一偏移与真实目录错位。
"""

from __future__ import annotations

import html
import io
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scoring.doc_parser import (  # noqa: E402
    _ensure_local_file,
    _parse_hex_rgb,
    _parse_styles_xml,
    compute_tender_bundle_sha256,
    decode_zip_filename as _decode_zip_filename,
    parse_docx,
    sha256_file,
)

W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
R_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
A_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
MC_NS = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
M_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
V_NS = "{urn:schemas-microsoft-com:vml}"
WP_NS = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"

for _pfx, _uri in (
    ("w", "http://schemas.openxmlformats.org/wordprocessingml/2006/main"),
    ("r", "http://schemas.openxmlformats.org/officeDocument/2006/relationships"),
    ("a", "http://schemas.openxmlformats.org/drawingml/2006/main"),
    ("wp", "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"),
    ("pic", "http://schemas.openxmlformats.org/drawingml/2006/picture"),
    ("mc", "http://schemas.openxmlformats.org/markup-compatibility/2006"),
    ("v", "urn:schemas-microsoft-com:vml"),
    ("o", "urn:schemas-microsoft-com:office:office"),
    ("m", "http://schemas.openxmlformats.org/officeDocument/2006/math"),
    ("wps", "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"),
    ("wpg", "http://schemas.microsoft.com/office/word/2010/wordprocessingGroup"),
    ("wpc", "http://schemas.microsoft.com/office/word/2010/wordprocessingCanvas"),
    ("w14", "http://schemas.microsoft.com/office/word/2010/wordml"),
    ("w15", "http://schemas.microsoft.com/office/word/2012/wordml"),
    ("wp14", "http://schemas.microsoft.com/office/word/2010/wordprocessingDrawing"),
):
    ET.register_namespace(_pfx, _uri)

CANONICAL_CORE_XML = (
    b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    b'<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
    b'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
    b'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
    b"<dc:title></dc:title><dc:creator></dc:creator><cp:lastModifiedBy></cp:lastModifiedBy>"
    b"</cp:coreProperties>"
)

CANONICAL_APP_XML = (
    b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    b'<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
    b"<Application>BidBench Neutral Package</Application>"
    b"</Properties>"
)

SWIFT_PDF_RENDERER = r"""
import Foundation
import PDFKit
import AppKit

let args = CommandLine.arguments
if args.count < 6 {
    fputs("Usage: render_pdf <pdf_path> <pages_dir> <md_out_path> <label_prefix> <page_file_prefix> [scale]\n", stderr)
    exit(1)
}
let pdfPath = args[1]
let pagesDir = args[2]
let mdOutPath = args[3]
let labelPrefix = args[4]
let filePrefix = args[5]
let scale = args.count >= 7 ? CGFloat(Double(args[6]) ?? 1.65) : 1.65

guard let doc = PDFDocument(url: URL(fileURLWithPath: pdfPath)) else {
    fputs("Failed to open PDF: \(pdfPath)\n", stderr)
    exit(2)
}

try FileManager.default.createDirectory(atPath: pagesDir, withIntermediateDirectories: true)

var mdChunks: [String] = []
let total = doc.pageCount
for i in 0..<total {
    guard let page = doc.page(at: i) else { continue }
    let pageNum = i + 1
    let pageStr = (page.string ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    mdChunks.append("=== [\(labelPrefix) 第 \(pageNum) 页 / 共 \(total) 页] ===\n\(pageStr)")

    let bounds = page.bounds(for: .mediaBox)
    let targetSize = NSSize(width: max(1, bounds.width * scale), height: max(1, bounds.height * scale))
    let img = page.thumbnail(of: targetSize, for: .mediaBox)
    if let tiff = img.tiffRepresentation,
       let rep = NSBitmapImageRep(data: tiff),
       let jpg = rep.representation(using: .jpeg, properties: [.compressionFactor: 0.84]) {
        let fname = String(format: "%@%03d.jpg", filePrefix, pageNum)
        let outURL = URL(fileURLWithPath: pagesDir).appendingPathComponent(fname)
        try jpg.write(to: outURL)
    }
}

let fullMd = mdChunks.joined(separator: "\n\n")
try fullMd.write(toFile: mdOutPath, atomically: true, encoding: .utf8)
print("{\"page_count\": \(total)}")
"""


def resolve_soffice_bin() -> str | None:
    for cand in (
        os.environ.get("SOFFICE_BIN", "").strip(),
        shutil.which("soffice") or "",
        shutil.which("libreoffice") or "",
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    ):
        if cand and Path(cand).exists():
            return cand
    return None


def load_brand_redactor(redaction_json: Path) -> tuple[list[re.Pattern[str]], list[re.Pattern[str]], str]:
    cfg = json.loads(redaction_json.read_text(encoding="utf-8"))
    repl = cfg.get("replacement_token", "[参评标书生成系统]")
    brand_pats = [re.compile(p, re.I) for p in cfg.get("brand_patterns", [])]
    disc_pats = [re.compile(p, re.I | re.M) for p in cfg.get("platform_disclaimer_block_patterns", [])]
    return brand_pats, disc_pats, repl


def _load_placeholder_redactor(redaction_json: Path) -> tuple[list[re.Pattern[str]], str]:
    cfg = json.loads(redaction_json.read_text(encoding="utf-8"))
    p_repl = cfg.get("placeholder_company_replacement", "[投标人名称]")
    p_pats = [re.compile(p, re.I) for p in cfg.get("placeholder_company_patterns", [])]
    return p_pats, p_repl


def scrub_text(
    text: str,
    brand_pats: list[re.Pattern[str]],
    disc_pats: list[re.Pattern[str]],
    repl: str,
    placeholder_pats: list[re.Pattern[str]] | None = None,
    placeholder_repl: str = "[投标人名称]",
) -> tuple[str, int]:
    hits = 0
    out = text
    for dp in disc_pats:
        out, n = dp.subn("", out)
        hits += n
    if placeholder_pats:
        for pp in placeholder_pats:
            out, n = pp.subn(placeholder_repl, out)
            hits += n
    for bp in brand_pats:
        out, n = bp.subn(repl, out)
        hits += n
    return out, hits


def _reencode_clean_image_bytes(raw_bytes: bytes, ext: str) -> bytes:
    """解码像素并重建纯净无 EXIF / 无 PNG tEXt·iTXt / 无 XMP·AIGC 元数据的位图字节流。"""
    low_ext = ext.lower()
    if low_ext not in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff", ".tif"}:
        return raw_bytes
    try:
        from PIL import Image  # type: ignore

        with Image.open(io.BytesIO(raw_bytes)) as im:
            im.load()
            if low_ext in {".jpg", ".jpeg"}:
                rgb_im = im.convert("RGB")
                clean_im = Image.frombytes("RGB", rgb_im.size, rgb_im.tobytes())
                buf = io.BytesIO()
                clean_im.save(buf, format="JPEG", quality=88, optimize=True)
                return buf.getvalue()
            mode = "RGBA" if ("A" in im.getbands() or im.mode == "P") else "RGB"
            conv = im.convert(mode)
            clean_im = Image.frombytes(mode, conv.size, conv.tobytes())
            buf = io.BytesIO()
            fmt = "WEBP" if low_ext == ".webp" else "PNG"
            clean_im.save(buf, format=fmt)
            return buf.getvalue()
    except Exception:
        return raw_bytes


def _xml_bool_on(el: ET.Element | None) -> bool:
    if el is None:
        return False
    val = (el.get(f"{W_NS}val") or "true").strip().lower()
    return val not in {"0", "false", "off", "none"}


def _is_hidden_or_injection_run(
    r_el: ET.Element,
    p_style: dict[str, Any],
    styles_map: dict[str, dict[str, Any]],
    *,
    cell_shd_fill: str | None = None,
    cell_has_themed_bg: bool = False,
) -> bool:
    """判定单个 <w:r> 是否属于隐藏字、微缩字（<5pt）或无深色单元格背景下的近白字/同底色伪装跨度。"""
    rpr = r_el.find(f"{W_NS}rPr")
    r_style: dict[str, Any] = {}
    if rpr is not None:
        rst = rpr.find(f"{W_NS}rStyle")
        if rst is not None:
            r_style = styles_map.get(rst.get(f"{W_NS}val") or "", {})

    hidden = bool(p_style.get("hidden") or r_style.get("hidden"))
    sz = r_style.get("sz") if r_style.get("sz") is not None else p_style.get("sz")
    color = r_style.get("color") or p_style.get("color")
    shd_fill = r_style.get("shd_fill") or p_style.get("shd_fill") or cell_shd_fill

    if rpr is not None:
        if _xml_bool_on(rpr.find(f"{W_NS}vanish")) or _xml_bool_on(rpr.find(f"{W_NS}webHidden")):
            hidden = True
        hl_el = rpr.find(f"{W_NS}highlight")
        if hl_el is not None:
            hl_val = (hl_el.get(f"{W_NS}val") or "none").strip().lower()
            if hl_val not in {"none", "white"}:
                shd_fill = "HIGHLIGHT"
        shd_el = rpr.find(f"{W_NS}shd")
        if shd_el is not None:
            fval = shd_el.get(f"{W_NS}fill")
            if fval and fval.lower() != "auto":
                shd_fill = fval
            elif shd_el.get(f"{W_NS}themeFill"):
                cell_has_themed_bg = True
        for sz_tag in ("sz", "szCs"):
            sz_el = rpr.find(f"{W_NS}{sz_tag}")
            if sz_el is not None and (sz_el.get(f"{W_NS}val") or "").isdigit():
                s_val = int(sz_el.get(f"{W_NS}val"))  # type: ignore[arg-type]
                sz = s_val if sz is None else min(sz, s_val)
        c_el = rpr.find(f"{W_NS}color")
        if c_el is not None:
            color = c_el.get(f"{W_NS}val")

    if hidden:
        return True
    if sz is not None and sz < 10:  # OpenXML 半磅单位，< 10 即 < 5pt
        return True
    rgb = _parse_hex_rgb(color)
    if rgb is not None:
        bg_rgb = _parse_hex_rgb(shd_fill) if shd_fill and shd_fill != "HIGHLIGHT" else None
        if (
            rgb[0] >= 240
            and rgb[1] >= 240
            and rgb[2] >= 240
            and bg_rgb is None
            and shd_fill != "HIGHLIGHT"
            and not cell_has_themed_bg
        ):
            return True
        if bg_rgb is not None and all(abs(rgb[k] - bg_rgb[k]) <= 8 for k in range(3)):
            return True
    return False


DISCLAIMER_HEADER_RE = re.compile(
    r"^[【《\[\(（\s]*(?:重要提示(?:与|及)?|特别提示(?:与|及)?)?(?:免责声明|AI\s*生成合成内容标识|AI\s*辅助生成须知|AI\s*生成(?:内容)?须知)[】》\]\)）\s]*$",
    re.I,
)


def _strip_leading_ai_disclaimer_blocks(body: ET.Element) -> int:
    """在 word/document.xml <w:body> 前 85 个块中精准定位并切除前置（含封面后第 2 页、表格或控件包裹）AI 平台《免责声明》页。"""
    children = list(body)
    scan_limit = min(len(children), 85)
    header_re = DISCLAIMER_HEADER_RE
    end_re = re.compile(
        r"(?:本公司不承担任何责任|不承担任何直接或间接责任|本公司概不负责|适用中华人民共和国法律|承担(?:法律)?责任)",
        re.I,
    )
    disclaimer_keywords_re = re.compile(
        r"(?:免责|AI\s*模型|AI\s*辅助|AI\s*生成|人工智能生成合成|参考初稿|法律意见|要约或承诺|责任限制|知识产权承诺与风险|您的责任与义务|不担保准确性|图片(?:及)?素材|使用本服务造成|修改或终止服务)",
        re.I,
    )
    bid_start_re = re.compile(
        r"^(?:投\s*标\s*文\s*件|响\s*应\s*文\s*件|技\s*术\s*标|目\s*录|第[一1]章\b)",
        re.I,
    )

    disc_start_idx: int | None = None
    nonempty_seen = 0
    for idx in range(scan_limit):
        ch = children[idx]
        if ch.tag == f"{W_NS}sectPr":
            break
        para_texts = [
            "".join((t.text or "") for t in p.iter(f"{W_NS}t")).strip()
            for p in ([ch] if ch.tag == f"{W_NS}p" else list(ch.iter(f"{W_NS}p")))
        ]
        para_texts = [x for x in para_texts if x]
        if not para_texts:
            continue
        nonempty_seen += len(para_texts)
        # 允许前面有不超过 15 行短封面页文字，一旦进入目录或第一章正文即停止扫描
        if nonempty_seen > 1 and any(re.match(r"^(?:目\s*录|第[一1]章\b)", pt) for pt in para_texts):
            break
        if header_re.match(para_texts[0]) or (
            ch.tag != f"{W_NS}p"
            and any(header_re.match(pt) for pt in para_texts[:3])
            and disclaimer_keywords_re.search("\n".join(para_texts))
        ):
            disc_start_idx = idx
            break
        if nonempty_seen > 45:
            break

    if disc_start_idx is None:
        return 0

    cut_end_idx = disc_start_idx
    start_block_txt = "".join((t.text or "") for t in children[disc_start_idx].iter(f"{W_NS}t")).strip()
    found_closing = bool(end_re.search(start_block_txt))

    for idx in range(disc_start_idx + 1, scan_limit):
        ch = children[idx]
        if ch.tag == f"{W_NS}sectPr":
            break
        txt = "".join((t.text or "") for t in ch.iter(f"{W_NS}t")).strip()
        if txt and bid_start_re.match(txt):
            break
        if not txt:
            if found_closing:
                cut_end_idx = idx
            continue
        if end_re.search(txt):
            cut_end_idx = idx
            found_closing = True
        elif disclaimer_keywords_re.search(txt):
            cut_end_idx = idx
        elif found_closing:
            break

    # 若位于文档最开头（disc_start_idx 前全为空段落），一并清理前导空段落
    real_start = 0 if all(
        not "".join((t.text or "") for t in children[k].iter(f"{W_NS}t")).strip()
        for k in range(0, disc_start_idx)
    ) else disc_start_idx

    removed = 0
    for idx in range(real_start, cut_end_idx + 1):
        ch = children[idx]
        if ch.tag != f"{W_NS}sectPr":
            body.remove(ch)
            removed += 1

    # 剥离紧接其后的残余空白分页符防止产生空白页
    new_children = list(body)
    for ch in new_children[real_start : real_start + 3]:
        if ch.tag == f"{W_NS}p":
            for r in ch.findall(f"{W_NS}r"):
                for br in list(r.findall(f"{W_NS}br")):
                    if br.get(f"{W_NS}type") == "page":
                        r.remove(br)
            txt = "".join((t.text or "") for t in ch.iter(f"{W_NS}t")).strip()
            if txt:
                break
    return removed


def _collect_direct_text_nodes(p_el: ET.Element, t_tag: str) -> list[ET.Element]:
    """仅收集当前段落自身的文本节点，绝不穿透内嵌 <w:txbxContent> 或 <mc:Fallback>，保护文本框与分页符。"""
    t_nodes: list[ET.Element] = []

    def _walk(node: ET.Element) -> None:
        for ch in node:
            if ch.tag in {f"{W_NS}txbxContent", f"{MC_NS}Fallback"}:
                continue
            if ch.tag == t_tag:
                t_nodes.append(ch)
            else:
                _walk(ch)

    _walk(p_el)
    return t_nodes


def _scrub_xml_bytes(
    xml_bytes: bytes,
    brand_pats: list[re.Pattern[str]],
    disc_pats: list[re.Pattern[str]],
    repl: str,
    *,
    is_main_doc: bool = False,
    is_header_footer: bool = False,
    styles_map: dict[str, dict[str, Any]] | None = None,
    placeholder_pats: list[re.Pattern[str]] | None = None,
    placeholder_repl: str = "[投标人名称]",
) -> tuple[bytes, int]:
    """在 OpenXML 树上执行：前置免责页切除 + 保护深色表头反白字的隐藏白字剥离 + 域代码/属性/页眉图片水印清洗。"""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return xml_bytes, 0

    total_hits = 0
    styles_map = styles_map or {}

    if is_main_doc:
        body = root.find(f"{W_NS}body")
        if body is not None:
            removed_blocks = _strip_leading_ai_disclaimer_blocks(body)
            if removed_blocks > 0:
                total_hits += 1

    # 0) 物理剥离修订删除节点（<w:del>/<w:moveFrom>，防 <w:delText> 未脱敏品牌词或注入以删除线印上 PDF 页图）与批注锚点
    strip_revision_tags = {
        f"{W_NS}del",
        f"{W_NS}moveFrom",
        f"{W_NS}commentRangeStart",
        f"{W_NS}commentRangeEnd",
        f"{W_NS}commentReference",
    }
    for parent in root.iter():
        for ch in list(parent):
            if ch.tag in strip_revision_tags:
                parent.remove(ch)

    # 页眉页脚中剥离内嵌图片/背景水印（<w:drawing> / <w:pict>），防止厂商页眉 Logo 印上 250 张渲染页图泄盲
    if is_header_footer:
        for parent in root.iter():
            for ch in list(parent):
                if ch.tag in {f"{W_NS}drawing", f"{W_NS}pict"}:
                    parent.remove(ch)
                    total_hits += 1

    parent_map = {child: parent for parent in root.iter() for child in parent}

    def _cell_bg_context(p_node: ET.Element) -> tuple[str | None, bool]:
        cur: ET.Element | None = p_node
        tc_el: ET.Element | None = None
        tr_el: ET.Element | None = None
        tbl_el: ET.Element | None = None
        while cur is not None:
            if tc_el is None and cur.tag == f"{W_NS}tc":
                tc_el = cur
            elif tr_el is None and cur.tag == f"{W_NS}tr":
                tr_el = cur
            elif tbl_el is None and cur.tag == f"{W_NS}tbl":
                tbl_el = cur
                break
            cur = parent_map.get(cur)

        c_fill: str | None = None
        c_themed = False
        ppr_local = p_node.find(f"{W_NS}pPr")
        if ppr_local is not None:
            pshd = ppr_local.find(f"{W_NS}shd")
            if pshd is not None:
                fv = pshd.get(f"{W_NS}fill")
                if fv and fv.lower() != "auto":
                    c_fill = fv
                if pshd.get(f"{W_NS}themeFill"):
                    c_themed = True
        if tc_el is not None:
            tcpr = tc_el.find(f"{W_NS}tcPr")
            if tcpr is not None:
                tshd = tcpr.find(f"{W_NS}shd")
                if tshd is not None:
                    fv = tshd.get(f"{W_NS}fill")
                    if fv and fv.lower() != "auto" and c_fill is None:
                        c_fill = fv
                    if tshd.get(f"{W_NS}themeFill"):
                        c_themed = True
        if tbl_el is not None:
            tbl_pr = tbl_el.find(f"{W_NS}tblPr")
            if tbl_pr is not None:
                tbl_shd = tbl_pr.find(f"{W_NS}shd")
                if tbl_shd is not None:
                    fv = tbl_shd.get(f"{W_NS}fill")
                    if fv and fv.lower() != "auto" and c_fill is None:
                        c_fill = fv
                    if tbl_shd.get(f"{W_NS}themeFill"):
                        c_themed = True
            if tr_el is not None:
                has_tbl_style = tbl_pr is not None and tbl_pr.find(f"{W_NS}tblStyle") is not None
                tr_pr = tr_el.find(f"{W_NS}trPr")
                is_hdr_row = (tr_pr is not None and tr_pr.find(f"{W_NS}tblHeader") is not None) or (
                    tbl_el.find(f"{W_NS}tr") is tr_el
                )
                if has_tbl_style and is_hdr_row:
                    c_themed = True
        return c_fill, c_themed

    # 1) 递归物理剥离段落及内联容器（hyperlink/ins/fldSimple/smartTag/sdtContent）下所有隐藏/近白/<5pt 微缩字 run（保护深色表头反白字！）
    def _prune_hidden_runs_in_container(
        container: ET.Element,
        p_style_ctx: dict[str, Any],
        c_fill_ctx: str | None,
        c_themed_ctx: bool,
    ) -> None:
        for ch in list(container):
            if ch.tag in {f"{W_NS}txbxContent", f"{MC_NS}Fallback", f"{W_NS}p", f"{W_NS}tbl"}:
                continue
            if ch.tag == f"{W_NS}r":
                if _is_hidden_or_injection_run(
                    ch,
                    p_style_ctx,
                    styles_map,
                    cell_shd_fill=c_fill_ctx,
                    cell_has_themed_bg=c_themed_ctx,
                ):
                    container.remove(ch)
            else:
                _prune_hidden_runs_in_container(ch, p_style_ctx, c_fill_ctx, c_themed_ctx)

    for p_el in root.iter(f"{W_NS}p"):
        p_style: dict[str, Any] = {}
        ppr = p_el.find(f"{W_NS}pPr")
        if ppr is not None:
            pst = ppr.find(f"{W_NS}pStyle")
            if pst is not None:
                p_style = styles_map.get(pst.get(f"{W_NS}val") or "", {})
        c_fill, c_themed = _cell_bg_context(p_el)
        _prune_hidden_runs_in_container(p_el, p_style, c_fill, c_themed)

    # 2) 清洗 XML 属性中的品牌水印/标题/超链接描述/修订批注作者与域代码
    sensitive_attrs = {"string", "descr", "title", "alt", "name", "author", "initials", "tooltip", "instr"}
    for el in root.iter():
        for attr_k in list(el.attrib.keys()):
            local_k = attr_k.split("}")[-1]
            if local_k in sensitive_attrs and el.attrib[attr_k]:
                if local_k in {"author", "initials"}:
                    if el.attrib[attr_k] != "Bidder":
                        el.attrib[attr_k] = "Bidder"
                else:
                    scrubbed_v, h = scrub_text(
                        el.attrib[attr_k], brand_pats, disc_pats, repl, placeholder_pats, placeholder_repl
                    )
                    if h > 0:
                        el.attrib[attr_k] = scrubbed_v
                        total_hits += h

    # 2b) 清洗 <w:instrText>（内联 HYPERLINK / DOCPROPERTY 域代码）与公式 <m:t>
    for extra_tag in (f"{W_NS}instrText", f"{M_NS}t"):
        for tn in root.iter(extra_tag):
            if tn.text:
                sc_t, h = scrub_text(tn.text, brand_pats, disc_pats, repl, placeholder_pats, placeholder_repl)
                if h > 0:
                    tn.text = sc_t
                    total_hits += h

    # 3) 对每个段落（外层段落与文本框内层段落分别独立处理）做跨 run 拼接品牌脱敏
    for p_tag, t_tag in ((f"{W_NS}p", f"{W_NS}t"), (f"{A_NS}p", f"{A_NS}t")):
        for p_el in root.iter(p_tag):
            t_nodes = _collect_direct_text_nodes(p_el, t_tag)
            if not t_nodes:
                continue
            combined = "".join((t.text or "") for t in t_nodes)
            if not combined:
                continue
            scrubbed, hits = scrub_text(combined, brand_pats, disc_pats, repl, placeholder_pats, placeholder_repl)
            if hits > 0:
                total_hits += hits
                t_nodes[0].text = scrubbed
                if t_tag == f"{W_NS}t":
                    t_nodes[0].set(XML_SPACE, "preserve")
                for extra_t in t_nodes[1:]:
                    extra_t.text = ""

    # 清理因 ElementTree 剥离未引用 xmlns 前缀导致的悬空 mc:Ignorable 属性（防止 LibreOffice SAX 解析报错）
    ign_attr = f"{MC_NS}Ignorable"
    for el in root.iter():
        if ign_attr in el.attrib:
            del el.attrib[ign_attr]

    return ET.tostring(root, encoding="utf-8", xml_declaration=True), total_hits


RELS_NS_URI = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS_URI = "http://schemas.openxmlformats.org/package/2006/content-types"


def _serialize_default_ns_xml(root: ET.Element, default_uri: str) -> bytes:
    """将单一默认命名空间的 OPC 包元数据（[Content_Types].xml / *.rels）无前缀序列化，避免 ElementTree 输出 ns0: 前缀导致 LibreOffice 拒载。"""
    ns_prefix = f"{{{default_uri}}}"
    for el in root.iter():
        if el.tag.startswith(ns_prefix):
            el.tag = el.tag[len(ns_prefix) :]
    root.set("xmlns", default_uri)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _scrub_content_types_bytes(xml_bytes: bytes) -> bytes:
    """若包内移除了 docProps/custom.xml 或 customXml/*，同步从 [Content_Types].xml 清理悬空 Override，且保持无前缀默认命名空间。"""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return xml_bytes
    modified = False
    for el in list(root):
        pn = (el.get("PartName") or "").lower()
        if (
            pn in {"/docprops/custom.xml", "/word/people.xml"}
            or pn.startswith(("/customxml/", "/docprops/thumbnail.", "/word/comments"))
        ):
            root.remove(el)
            modified = True
    if not modified:
        return xml_bytes
    return _serialize_default_ns_xml(root, CT_NS_URI)


def _scrub_rels_bytes(
    xml_bytes: bytes,
    brand_pats: list[re.Pattern[str]],
) -> tuple[bytes, int]:
    """清洗 *.rels 中指向竞品品牌官网域名的外部超链接及已剥离 customXml 的悬空引用，保持 OPC 默认命名空间（严禁输出 ns0: 前缀导致 LibreOffice 拒载）。"""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return xml_bytes, 0
    hits = 0
    modified = False
    for rel in list(root):
        tgt = rel.get("Target") or ""
        is_ext = rel.get("TargetMode") == "External" or tgt.startswith(("http://", "https://"))
        if not is_ext:
            low_tgt = tgt.lstrip("/").lower()
            if (
                low_tgt in {"docprops/custom.xml", "people.xml", "word/people.xml"}
                or "customxml/" in low_tgt
                or low_tgt.startswith(("docprops/thumbnail.", "comments", "word/comments"))
            ):
                root.remove(rel)
                modified = True
                continue
        elif tgt:
            if any(bp.search(tgt) for bp in brand_pats):
                rel.set("Target", "https://example.invalid/")
                hits += 1
                modified = True
    if not modified:
        return xml_bytes, 0
    return _serialize_default_ns_xml(root, RELS_NS_URI), hits


def create_scrubbed_docx(
    src_docx: Path,
    dst_docx: Path,
    brand_pats: list[re.Pattern[str]],
    disc_pats: list[re.Pattern[str]],
    repl: str,
    placeholder_pats: list[re.Pattern[str]] | None = None,
    placeholder_repl: str = "[投标人名称]",
) -> tuple[int, int]:
    """生成物理脱敏、图像元数据重编码清洗与归一化后的 .docx 副本，返回 (脱敏命中数, 原始 lastRenderedPageBreak 计数)。"""
    _ensure_local_file(src_docx)
    dst_docx.parent.mkdir(parents=True, exist_ok=True)
    total_hits = 0
    lrpb_count = 0

    scrub_xml_re = re.compile(
        r"^word/(document|header\d*|footer\d*|footnotes|endnotes|comments\w*|diagrams/\w+\d*|charts/chart\d*)\.xml$",
        re.I,
    )
    hdr_ftr_re = re.compile(r"^word/(?:header|footer)\d*\.xml$", re.I)
    rels_re = re.compile(r"^(?:_rels/\.rels|word/_rels/.*\.rels)$", re.I)

    with zipfile.ZipFile(src_docx, "r") as zin:
        styles_map = _parse_styles_xml(zin)
        if "word/document.xml" in zin.namelist():
            lrpb_count = zin.read("word/document.xml").count(b"lastRenderedPageBreak")

        with zipfile.ZipFile(dst_docx, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            wrote_core = False
            wrote_app = False
            for item in zin.infolist():
                fn = item.filename
                low_fn = fn.lower()
                if (
                    low_fn in {"docprops/custom.xml", "word/people.xml"}
                    or low_fn.startswith(("customxml/", "docprops/thumbnail.", "word/comments"))
                ):
                    continue
                if fn == "docProps/core.xml":
                    zout.writestr(fn, CANONICAL_CORE_XML)
                    wrote_core = True
                    continue
                if fn == "docProps/app.xml":
                    zout.writestr(fn, CANONICAL_APP_XML)
                    wrote_app = True
                    continue

                data = zin.read(fn)
                if fn == "[Content_Types].xml":
                    data = _scrub_content_types_bytes(data)
                elif scrub_xml_re.match(fn):
                    data, hits = _scrub_xml_bytes(
                        data,
                        brand_pats,
                        disc_pats,
                        repl,
                        is_main_doc=(fn == "word/document.xml"),
                        is_header_footer=bool(hdr_ftr_re.match(fn)),
                        styles_map=styles_map,
                        placeholder_pats=placeholder_pats,
                        placeholder_repl=placeholder_repl,
                    )
                    total_hits += hits
                elif rels_re.match(fn):
                    data, hits = _scrub_rels_bytes(data, brand_pats)
                    total_hits += hits
                elif low_fn.endswith(".svg"):
                    svg_txt = data.decode("utf-8", errors="ignore")
                    clean_svg, hits = scrub_text(
                        svg_txt, brand_pats, disc_pats, repl, placeholder_pats, placeholder_repl
                    )
                    if hits > 0:
                        data = clean_svg.encode("utf-8")
                        total_hits += hits
                elif low_fn.startswith("word/media/"):
                    data = _reencode_clean_image_bytes(data, Path(fn).suffix)
                zout.writestr(fn, data)

            if not wrote_core:
                zout.writestr("docProps/core.xml", CANONICAL_CORE_XML)
            if not wrote_app:
                zout.writestr("docProps/app.xml", CANONICAL_APP_XML)

    return total_hits, lrpb_count


def render_pdf_to_pages_and_md(
    pdf_path: Path,
    pages_dir: Path,
    md_out_path: Path,
    label_prefix: str,
    *,
    page_file_prefix: str = "page_",
    scale: float = 1.65,
) -> int:
    """将 PDF 逐页导出为高清 JPG（~120 DPI）+ 带精确页码边界的 Markdown 文本索引。"""
    pages_dir.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin" and shutil.which("swift"):
        with tempfile.NamedTemporaryFile("w", suffix=".swift", delete=False, encoding="utf-8") as sf:
            sf.write(SWIFT_PDF_RENDERER)
            swift_script = Path(sf.name)
        try:
            proc = subprocess.run(
                [
                    "swift",
                    str(swift_script),
                    str(pdf_path),
                    str(pages_dir),
                    str(md_out_path),
                    label_prefix,
                    page_file_prefix,
                    str(scale),
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=600,
            )
            info = json.loads(proc.stdout.strip().splitlines()[-1])
            return int(info["page_count"])
        finally:
            swift_script.unlink(missing_ok=True)

    from pypdf import PdfReader  # type: ignore

    reader = PdfReader(str(pdf_path))
    total = len(reader.pages)
    chunks: list[str] = []
    for idx, pg in enumerate(reader.pages, start=1):
        txt = (pg.extract_text() or "").strip()
        chunks.append(f"=== [{label_prefix} 第 {idx} 页 / 共 {total} 页] ===\n{txt}")
    md_out_path.write_text("\n\n".join(chunks), encoding="utf-8")

    pdftoppm_bin = shutil.which("pdftoppm")
    if not pdftoppm_bin:
        raise RuntimeError("Linux 环境下缺少 pdftoppm（请安装 poppler-utils），禁止生成空白页面图像目录。")
    dpi = max(120, int(round(72 * scale)))
    raw_prefix = pages_dir / f"_raw_{page_file_prefix}"
    subprocess.run(
        [pdftoppm_bin, "-jpeg", "-r", str(dpi), str(pdf_path), str(raw_prefix)],
        check=True,
        capture_output=True,
        timeout=600,
    )
    for p in sorted(pages_dir.glob(f"_raw_{page_file_prefix}-*.jpg")):
        m = re.search(r"-(\d+)\.jpg$", p.name)
        if m:
            p.rename(pages_dir / f"{page_file_prefix}{int(m.group(1)):03d}.jpg")
    return total


def _parse_rels(zf: zipfile.ZipFile, rels_path: str = "word/_rels/document.xml.rels") -> dict[str, str]:
    if rels_path not in zf.namelist():
        return {}
    root = ET.fromstring(zf.read(rels_path))
    mapping: dict[str, str] = {}
    for rel in root:
        rid = rel.get("Id")
        target = rel.get("Target")
        if rid and target and rel.get("TargetMode") != "External":
            clean = urllib.parse.unquote(target.replace("\\", "/")).lstrip("/")
            if not clean.startswith("word/"):
                clean = f"word/{clean}"
            mapping[rid] = os.path.normpath(clean).replace("\\", "/")
    return mapping


def _extract_docx_rich_dom_and_media(
    scrubbed_docx: Path,
    media_dir: Path,
) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    """提取打印级兜底 HTML、零指纹 media_index.json（不含 orig_zip_entry）及全量无截断 toc_diagnostics.json。"""
    media_dir.mkdir(parents=True, exist_ok=True)
    media_records: list[dict[str, Any]] = []
    toc_entries: list[dict[str, Any]] = []
    toc_warnings: list[str] = []
    actual_headings: list[dict[str, Any]] = []
    html_parts: list[str] = []

    with zipfile.ZipFile(scrubbed_docx, "r") as zf:
        rels = _parse_rels(zf)
        heading_styles: dict[str, int] = {}
        if "word/styles.xml" in zf.namelist():
            sroot = ET.fromstring(zf.read("word/styles.xml"))
            cn_map = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6}
            for st in sroot.findall(f"{W_NS}style"):
                sid = st.get(f"{W_NS}styleId")
                nm_el = st.find(f"{W_NS}name")
                nm = (nm_el.get(f"{W_NS}val") if nm_el is not None else "") or ""
                lvl = None
                m1 = re.search(r"heading\s*(\d+)", nm, re.I)
                m2 = re.search(r"标题\s*(\d+)", nm)
                m3 = re.search(r"([一二三四五六])级标题", nm)
                if m1:
                    lvl = int(m1.group(1))
                elif m2:
                    lvl = int(m2.group(1))
                elif m3:
                    lvl = cn_map[m3.group(1)]
                else:
                    ppr = st.find(f"{W_NS}pPr")
                    if ppr is not None:
                        ol = ppr.find(f"{W_NS}outlineLvl")
                        if ol is not None and (ol.get(f"{W_NS}val") or "").isdigit():
                            v = int(ol.get(f"{W_NS}val"))  # type: ignore[arg-type]
                            if v < 6:
                                lvl = v + 1
                if sid and lvl:
                    heading_styles[sid] = min(lvl, 6)

        doc_bytes = zf.read("word/document.xml")
        raw_xml_str = doc_bytes.decode("utf-8", errors="ignore")
        if "错误！未定义书签" in raw_xml_str or "Error! Bookmark not defined" in raw_xml_str:
            toc_warnings.append("检测到目录或交叉引用存在「错误！未定义书签」断链")
        has_toc_field = "TOC " in raw_xml_str

        droot = ET.fromstring(doc_bytes)
        body = droot.find(f"{W_NS}body")
        if body is None:
            body = droot

        img_counter = 0
        exported_zip_paths: dict[str, str] = {}
        para_idx = 0
        last_nonempty_text = ""

        def export_image_by_rid(rid: str, context_hint: str) -> str | None:
            nonlocal img_counter
            zpath = rels.get(rid)
            if not zpath or zpath not in zf.namelist():
                return None
            if zpath in exported_zip_paths:
                return exported_zip_paths[zpath]

            img_counter += 1
            ext = Path(zpath).suffix.lower() or ".png"
            # 统一输出中性扩展名（将 .jpeg 归并为 .jpg，其他非常规位图转存 .png，抹除生成器命名指纹）
            norm_ext = ".jpg" if ext in {".jpg", ".jpeg"} else ext
            out_name = f"IMG_{img_counter:03d}{norm_ext}"
            out_path = media_dir / out_name
            out_path.write_bytes(_reencode_clean_image_bytes(zf.read(zpath), norm_ext))
            if norm_ext not in {".png", ".jpg", ".webp", ".gif"}:
                try:
                    from PIL import Image  # type: ignore

                    with Image.open(out_path) as im:
                        png_name = f"IMG_{img_counter:03d}.png"
                        im.save(media_dir / png_name)
                        out_path.unlink(missing_ok=True)
                        out_name = png_name
                except Exception:
                    pass
            width, height = None, None
            try:
                from PIL import Image  # type: ignore

                with Image.open(media_dir / out_name) as im:
                    width, height = im.size
            except Exception:
                pass
            rel_file = f"media/{out_name}"
            exported_zip_paths[zpath] = rel_file
            media_records.append(
                {
                    "image_id": f"IMG_{img_counter:03d}",
                    "file": rel_file,
                    "width": width,
                    "height": height,
                    "context_before": context_hint[:160],
                }
            )
            return rel_file

        def render_paragraph(p_el: ET.Element, in_sdt_toc: bool = False) -> str:
            nonlocal para_idx, last_nonempty_text
            para_idx += 1

            has_page_break = any(br.get(f"{W_NS}type") == "page" for br in p_el.findall(f".//{W_NS}br"))
            ppr = p_el.find(f"{W_NS}pPr")
            hlvl: int | None = None
            pstyle_val = ""
            if ppr is not None:
                if ppr.find(f"{W_NS}pageBreakBefore") is not None:
                    has_page_break = True
                pst = ppr.find(f"{W_NS}pStyle")
                if pst is not None:
                    pstyle_val = pst.get(f"{W_NS}val") or ""
                    hlvl = heading_styles.get(pstyle_val)
                ol = ppr.find(f"{W_NS}outlineLvl")
                if hlvl is None and ol is not None and (ol.get(f"{W_NS}val") or "").isdigit():
                    v = int(ol.get(f"{W_NS}val"))  # type: ignore[arg-type]
                    if v < 6:
                        hlvl = v + 1

            texts: list[str] = []
            imgs_html: list[str] = []

            def walk_node(node: ET.Element) -> None:
                for ch in node:
                    if ch.tag == f"{MC_NS}Fallback":
                        continue
                    if ch.tag == f"{W_NS}t" and ch.text:
                        texts.append(ch.text)
                    elif ch.tag == f"{W_NS}tab":
                        texts.append("\t")
                    elif ch.tag == f"{A_NS}blip":
                        rid = ch.get(f"{R_NS}embed")
                        if rid:
                            rel_img = export_image_by_rid(rid, "".join(texts) or last_nonempty_text)
                            if rel_img:
                                imgs_html.append(
                                    f'<div class="figure"><img src="{html.escape(rel_img)}" /><div class="fig-tag">[{html.escape(Path(rel_img).stem)}]</div></div>'
                                )
                    elif ch.tag == f"{V_NS}imagedata":
                        rid = ch.get(f"{R_NS}id")
                        if rid:
                            rel_img = export_image_by_rid(rid, "".join(texts) or last_nonempty_text)
                            if rel_img:
                                imgs_html.append(
                                    f'<div class="figure"><img src="{html.escape(rel_img)}" /><div class="fig-tag">[{html.escape(Path(rel_img).stem)}]</div></div>'
                                )
                    else:
                        walk_node(ch)

            walk_node(p_el)
            raw_txt = "".join(texts).strip()
            if raw_txt:
                last_nonempty_text = raw_txt

            is_toc_style = bool(re.match(r"^toc\s*\d*", pstyle_val, re.I) or "目录" in pstyle_val)
            m_toc = re.match(r"^(.+?)(?:[\t\.·…]{2,}|\t|\s{2,})\s*(\d+)\s*$", raw_txt)
            if (in_sdt_toc or is_toc_style or (para_idx <= 450 and m_toc and not hlvl)) and raw_txt:
                claimed_title = m_toc.group(1).strip() if m_toc else raw_txt
                claimed_page = int(m_toc.group(2)) if m_toc else None
                toc_entries.append(
                    {
                        "raw_line": raw_txt,
                        "claimed_title": claimed_title,
                        "claimed_page": claimed_page,
                    }
                )

            if hlvl and raw_txt and not in_sdt_toc and not is_toc_style:
                actual_headings.append({"level": hlvl, "title": raw_txt})

            out_chunks: list[str] = []
            if has_page_break:
                out_chunks.append('<div class="page-break"></div>')
            if raw_txt:
                esc_txt = html.escape(raw_txt).replace("\t", "&emsp;&emsp;")
                if hlvl and not in_sdt_toc and not is_toc_style:
                    lvl = min(max(hlvl, 1), 4)
                    out_chunks.append(f"<h{lvl}>{esc_txt}</h{lvl}>")
                else:
                    cls = "toc-line" if (in_sdt_toc or is_toc_style) else "para"
                    out_chunks.append(f'<p class="{cls}">{esc_txt}</p>')
            out_chunks.extend(imgs_html)
            return "\n".join(out_chunks)

        def render_table(tbl_el: ET.Element) -> str:
            rows_html: list[str] = []
            for tr in tbl_el.findall(f"{W_NS}tr"):
                cells_html: list[str] = []
                for tc in tr.findall(f"{W_NS}tc"):
                    colspan_attr = ""
                    tcpr = tc.find(f"{W_NS}tcPr")
                    if tcpr is not None:
                        gs = tcpr.find(f"{W_NS}gridSpan")
                        if gs is not None and (gs.get(f"{W_NS}val") or "").isdigit():
                            span = int(gs.get(f"{W_NS}val"))  # type: ignore[arg-type]
                            if span > 1:
                                colspan_attr = f' colspan="{span}"'
                        vm = tcpr.find(f"{W_NS}vMerge")
                        if vm is not None and vm.get(f"{W_NS}val") is None:
                            cells_html.append(f"<td{colspan_attr}></td>")
                            continue
                    inner: list[str] = []
                    for sub in tc:
                        if sub.tag == f"{W_NS}p":
                            inner.append(render_paragraph(sub, in_sdt_toc=False))
                        elif sub.tag == f"{W_NS}tbl":
                            inner.append(render_table(sub))
                    cells_html.append(f"<td{colspan_attr}>{''.join(inner)}</td>")
                rows_html.append(f"<tr>{''.join(cells_html)}</tr>")
            return f'<table><tbody>{"".join(rows_html)}</tbody></table>'

        def walk_block_container(container: ET.Element, in_sdt_toc: bool = False) -> None:
            for child in container:
                if child.tag == f"{W_NS}p":
                    chunk = render_paragraph(child, in_sdt_toc=in_sdt_toc)
                    if chunk:
                        html_parts.append(chunk)
                elif child.tag == f"{W_NS}tbl":
                    html_parts.append(render_table(child))
                elif child.tag == f"{W_NS}sdt":
                    sdt_xml = ET.tostring(child, encoding="unicode")
                    is_toc = (
                        ("TOC" in sdt_xml)
                        or ("docPartGallery" in sdt_xml and "Table of Contents" in sdt_xml)
                        or ("目录" in sdt_xml[:600])
                    )
                    content = child.find(f"{W_NS}sdtContent")
                    if content is not None:
                        walk_block_container(content, in_sdt_toc=in_sdt_toc or is_toc)

        walk_block_container(body, in_sdt_toc=False)

        diag_files = sorted(n for n in zf.namelist() if re.match(r"^word/diagrams/data\d+\.xml$", n))
        smartart_items: list[dict[str, Any]] = []
        for idx_d, df in enumerate(diag_files, start=1):
            d_el = ET.fromstring(zf.read(df))
            d_texts = [t.text.strip() for t in d_el.iter(f"{A_NS}t") if t.text and t.text.strip()]
            if d_texts:
                smartart_items.append({"diagram_id": f"SMARTART_{idx_d:02d}", "nodes": d_texts[:120]})
                html_parts.append(
                    f'<div class="para"><strong>[SmartArt 流程图 {idx_d}]</strong>：'
                    f'{html.escape(" → ".join(d_texts[:60]))}</div>'
                )

    if not toc_entries and not has_toc_field:
        toc_warnings.append("未检测到显式目录条目或 Word TOC 目录域")
    elif has_toc_field and not any(e["claimed_page"] is not None for e in toc_entries):
        toc_warnings.append("存在 Word TOC 目录域，但未缓存具体页码数值（打开文档若不手动更新域则不显示页码）")

    full_html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<style>
  @page {{ size: A4; margin: 20mm 18mm 20mm 18mm; }}
  body {{
    font-family: "PingFang SC", "Noto Sans CJK SC", "WenQuanYi Micro Hei", "Microsoft YaHei", sans-serif;
    font-size: 11pt;
    line-height: 1.72;
    color: #111827;
    margin: 0;
    padding: 0;
    word-break: break-word;
  }}
  h1 {{ font-size: 16pt; margin: 16pt 0 8pt 0; page-break-after: avoid; }}
  h2 {{ font-size: 13.5pt; margin: 13pt 0 6pt 0; page-break-after: avoid; }}
  h3 {{ font-size: 11.5pt; margin: 10pt 0 4pt 0; page-break-after: avoid; }}
  h4 {{ font-size: 11pt; margin: 8pt 0 3pt 0; page-break-after: avoid; }}
  p.para {{ margin: 0 0 6pt 0; }}
  p.toc-line {{ margin: 0 0 3pt 0; font-size: 10pt; color: #374151; }}
  .page-break {{ page-break-before: always; break-before: page; height: 0; }}
  table {{ width: 100%; border-collapse: collapse; margin: 8pt 0; font-size: 9.5pt; line-height: 1.48; }}
  td, th {{ border: 1px solid #6b7280; padding: 4pt 5pt; vertical-align: top; }}
  tr {{ page-break-inside: avoid; }}
  .figure {{ margin: 8pt auto; text-align: center; page-break-inside: avoid; }}
  .figure img {{ max-width: 96%; max-height: 210mm; height: auto; border: 1px solid #e5e7eb; }}
  .fig-tag {{ font-size: 8pt; color: #6b7280; margin-top: 2pt; }}
</style>
</head>
<body>
{"".join(html_parts)}
</body>
</html>
"""

    toc_diag: dict[str, Any] = {
        "has_word_toc_field": has_toc_field,
        "toc_warnings": toc_warnings,
        "toc_entry_count": len(toc_entries),
        "toc_entries": toc_entries,
        "actual_heading_count": len(actual_headings),
        "actual_headings": actual_headings,
        "smartart_diagrams": smartart_items,
    }
    return full_html, media_records, toc_diag


def _build_soffice_env() -> dict[str, str]:
    """在 macOS 与 Linux (Ubuntu CI) 无头模式下为 LibreOffice 显式注入中文 Fontconfig 配置
    （确保 Windows 标书常见字体 宋体/仿宋_GB2312/微软雅黑/黑体/楷体 及缺 w:eastAsia 属性的西文字体段落 100% 映射/回退至 CJK 字库，杜绝缺字页图）。
    """
    env = dict(os.environ)
    if env.get("FONTCONFIG_FILE"):
        return env
    if sys.platform == "darwin":
        fc_root = Path(tempfile.gettempdir()).resolve() / "bidbench_lo_fontconfig_v1"
        fc_cache = fc_root / "cache"
        fc_cache.mkdir(parents=True, exist_ok=True)
        fc_conf = fc_root / "fonts.conf"
        conf_xml = f"""<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">
<fontconfig>
  <dir>/System/Library/Fonts</dir>
  <dir>/System/Library/Fonts/Supplemental</dir>
  <dir>/Library/Fonts</dir>
  <cachedir>{fc_cache}</cachedir>

  <match target="pattern">
    <edit name="family" mode="prepend" binding="strong">
      <string>Songti SC</string>
      <string>PingFang SC</string>
      <string>Arial Unicode MS</string>
    </edit>
  </match>
</fontconfig>
"""
        if not fc_conf.exists() or fc_conf.read_text(encoding="utf-8") != conf_xml:
            fc_conf.write_text(conf_xml, encoding="utf-8")
        env["FONTCONFIG_FILE"] = str(fc_conf)
    elif sys.platform.startswith("linux") and Path("/etc/fonts/fonts.conf").is_file():
        fc_root = Path(tempfile.gettempdir()).resolve() / "bidbench_lo_linux_fc_v1"
        fc_cache = fc_root / "cache"
        fc_cache.mkdir(parents=True, exist_ok=True)
        fc_conf = fc_root / "fonts.conf"
        conf_xml = f"""<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">
<fontconfig>
  <include ignore_missing="yes">/etc/fonts/fonts.conf</include>
  <cachedir>{fc_cache}</cachedir>

  <alias>
    <family>SimSun</family>
    <prefer><family>Noto Serif CJK SC</family><family>Noto Sans CJK SC</family><family>WenQuanYi Zen Hei</family></prefer>
  </alias>
  <alias>
    <family>宋体</family>
    <prefer><family>Noto Serif CJK SC</family><family>Noto Sans CJK SC</family><family>WenQuanYi Zen Hei</family></prefer>
  </alias>
  <alias>
    <family>FangSong</family>
    <prefer><family>Noto Serif CJK SC</family><family>Noto Sans CJK SC</family><family>WenQuanYi Zen Hei</family></prefer>
  </alias>
  <alias>
    <family>仿宋</family>
    <prefer><family>Noto Serif CJK SC</family><family>Noto Sans CJK SC</family><family>WenQuanYi Zen Hei</family></prefer>
  </alias>
  <alias>
    <family>仿宋_GB2312</family>
    <prefer><family>Noto Serif CJK SC</family><family>Noto Sans CJK SC</family><family>WenQuanYi Zen Hei</family></prefer>
  </alias>
  <alias>
    <family>KaiTi</family>
    <prefer><family>Noto Serif CJK SC</family><family>Noto Sans CJK SC</family><family>WenQuanYi Zen Hei</family></prefer>
  </alias>
  <alias>
    <family>楷体</family>
    <prefer><family>Noto Serif CJK SC</family><family>Noto Sans CJK SC</family><family>WenQuanYi Zen Hei</family></prefer>
  </alias>
  <alias>
    <family>Microsoft YaHei</family>
    <prefer><family>Noto Sans CJK SC</family><family>WenQuanYi Micro Hei</family><family>WenQuanYi Zen Hei</family></prefer>
  </alias>
  <alias>
    <family>微软雅黑</family>
    <prefer><family>Noto Sans CJK SC</family><family>WenQuanYi Micro Hei</family><family>WenQuanYi Zen Hei</family></prefer>
  </alias>
  <alias>
    <family>SimHei</family>
    <prefer><family>Noto Sans CJK SC</family><family>WenQuanYi Zen Hei</family></prefer>
  </alias>
  <alias>
    <family>黑体</family>
    <prefer><family>Noto Sans CJK SC</family><family>WenQuanYi Zen Hei</family></prefer>
  </alias>

  <match target="pattern">
    <edit name="family" mode="append" binding="strong">
      <string>Noto Sans CJK SC</string>
      <string>Noto Serif CJK SC</string>
      <string>WenQuanYi Zen Hei</string>
      <string>WenQuanYi Micro Hei</string>
    </edit>
  </match>
</fontconfig>
"""
        if not fc_conf.exists() or fc_conf.read_text(encoding="utf-8") != conf_xml:
            fc_conf.write_text(conf_xml, encoding="utf-8")
        env["FONTCONFIG_FILE"] = str(fc_conf)
    return env


def assert_pdf_cjk_render_integrity(struct_text: str, pages_md_text: str, label: str = "submission") -> dict[str, Any]:
    """硬门禁：校验无头 PDF 渲染后的中文字符总量与去重字库完整度，彻底阻断缺中文字体/豆腐块页图流入多模态评标。"""
    cjk_re = re.compile(r"[\u4e00-\u9fff]")
    # 剥离我们人工拼上去的 `=== [参评标书 第 X 页 / 共 Y 页] ===` 页眉标签，只统计真实 PDF 页面提取出的汉字
    pure_pdf_body = re.sub(r"===\s*\[[^\]]*?第\s*\d+\s*页[^\]]*?\]\s*===", "", pages_md_text)
    struct_chars = cjk_re.findall(struct_text)
    pdf_chars = cjk_re.findall(pure_pdf_body)

    struct_total = len(struct_chars)
    pdf_total = len(pdf_chars)
    struct_distinct = len(set(struct_chars))
    pdf_distinct = len(set(pdf_chars))

    total_ratio = round(pdf_total / struct_total, 3) if struct_total > 0 else 1.0
    distinct_ratio = round(pdf_distinct / struct_distinct, 3) if struct_distinct > 0 else 1.0

    if struct_total >= 200 and (total_ratio < 0.75 or distinct_ratio < 0.80):
        raise RuntimeError(
            f"[中文字体渲染失真硬门禁拦截] {label}: DOCX 结构化汉字 {struct_total} 字（去重 {struct_distinct} 字），"
            f"但渲染 PDF 仅提取出 {pdf_total} 字（去重 {pdf_distinct} 字，total_ratio={total_ratio}, distinct_ratio={distinct_ratio}）。"
            "请检查无头排版引擎的中文字体 Fontconfig 配置！"
        )
    return {
        "struct_cjk_total": struct_total,
        "pdf_cjk_total": pdf_total,
        "cjk_total_ratio": total_ratio,
        "struct_cjk_distinct": struct_distinct,
        "pdf_cjk_distinct": pdf_distinct,
        "cjk_distinct_ratio": distinct_ratio,
    }


def convert_docx_to_paginated_pdf(scrubbed_docx: Path, html_path: Path | None, out_pdf: Path) -> str:
    """使用 LibreOffice 无头排版（精确遵循 OpenXML 原生页边距、字号与行距），带 600s 超时与独立临时配置目录重试自愈。"""
    soffice_bin = resolve_soffice_bin()
    if not soffice_bin:
        raise RuntimeError(f"未检测到 LibreOffice (soffice)，无法执行确定性 PDF 分页排版: {scrubbed_docx.name}")

    last_exc: Exception | None = None
    for attempt in (1, 2):
        with tempfile.TemporaryDirectory(prefix="bb_lo_out_") as tmp_out:
            tmp_root = Path(tmp_out).resolve()
            out_resolved = tmp_root / "pdf_out"
            out_resolved.mkdir(parents=True, exist_ok=True)
            lo_profile_uri = (tmp_root / f"lo_profile_{attempt}").as_uri()
            src_resolved = scrubbed_docx.resolve()
            try:
                subprocess.run(
                    [
                        soffice_bin,
                        f"-env:UserInstallation={lo_profile_uri}",
                        "--headless",
                        "--nologo",
                        "--nofirststartwizard",
                        "--convert-to",
                        "pdf",
                        "--outdir",
                        str(out_resolved),
                        str(src_resolved),
                    ],
                    env=_build_soffice_env(),
                    check=True,
                    capture_output=True,
                    timeout=600,
                )
                gen = out_resolved / f"{src_resolved.stem}.pdf"
                if gen.exists() and gen.stat().st_size > 0:
                    shutil.move(str(gen), str(out_pdf))
                    return "libreoffice-headless"
                raise RuntimeError(f"LibreOffice 退出码 0 但未生成 PDF 文件: {gen}")
            except Exception as exc:
                last_exc = exc
    raise RuntimeError(f"LibreOffice 转换 PDF 连续 2 次失败 ({scrubbed_docx.name}): {last_exc}")


def prepare_tender_bundle(tender_input: Path, out_dir: Path) -> dict[str, Any]:
    """全量解包并渲染招标输入目录（或单文件）：覆盖主招标文件、澄清/更正公告及全部技术附件。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    unpack_dir = out_dir / "raw_attachments"
    unpack_dir.mkdir(parents=True, exist_ok=True)

    raw_sources: list[Path] = []
    if tender_input.is_dir():
        for p in sorted(tender_input.rglob("*")):
            if p.is_file() and not p.name.startswith(("~$", ".")):
                _ensure_local_file(p)
                raw_sources.append(p)
    else:
        _ensure_local_file(tender_input)
        raw_sources.append(tender_input)

    if not raw_sources:
        raise FileNotFoundError(f"未找到任何招标输入文件: {tender_input}")

    combined_sha, source_hashes = compute_tender_bundle_sha256(tender_input)

    doc_files: list[tuple[str, Path]] = []
    seen_doc_shas: set[str] = set()
    for src in raw_sources:
        if src.suffix.lower() == ".zip":
            with zipfile.ZipFile(src, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    decoded_rel = _decode_zip_filename(info).lstrip("/\\")
                    rel_parts = [pt for pt in Path(decoded_rel).parts if pt not in ("..", ".")]
                    if not rel_parts or rel_parts[-1].startswith(("~$", ".")):
                        continue
                    safe_rel = Path(*rel_parts)
                    dst = unpack_dir / safe_rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(zf.read(info.filename))
                    if dst.suffix.lower() in {".pdf", ".docx", ".doc"}:
                        d_sha = sha256_file(dst)
                        if d_sha not in seen_doc_shas:
                            seen_doc_shas.add(d_sha)
                            doc_files.append((safe_rel.as_posix(), dst))
        elif src.suffix.lower() in {".pdf", ".docx", ".doc"}:
            dst = unpack_dir / src.name
            shutil.copy2(src, dst)
            d_sha = sha256_file(dst)
            if d_sha not in seen_doc_shas:
                seen_doc_shas.add(d_sha)
                doc_files.append((src.name, dst))

    if not doc_files:
        raise ValueError(f"招标材料中未找到任何可解析的 .pdf/.docx/.doc 文档: {tender_input}")

    # 排序优先级：① 更正/澄清/答疑公告最前（法定效力优先）；② 主招标/磋商/采购文件居中；③ 其余附件按名称排列
    def _doc_priority(item: tuple[str, Path]) -> tuple[int, int, str]:
        rel_name, p = item
        if any(k in rel_name for k in ("更正", "澄清", "变更", "补遗", "答疑")):
            return (0, -p.stat().st_size, rel_name)
        if any(k in rel_name for k in ("招标", "采购", "磋商", "谈判", "比选")):
            return (1, -p.stat().st_size, rel_name)
        return (2, -p.stat().st_size, rel_name)

    doc_files.sort(key=_doc_priority)

    pages_dir = out_dir / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)
    all_md_sections: list[str] = []
    rendered_docs_meta: list[dict[str, Any]] = []
    total_pages_all = 0

    for doc_idx, (rel_name, doc_p) in enumerate(doc_files, start=1):
        sfx = doc_p.suffix.lower()
        doc_pdf = out_dir / ( "tender.pdf" if doc_idx == 1 and len(doc_files) == 1 else f"tender_doc{doc_idx:02d}.pdf" )
        page_prefix = "page_" if len(doc_files) == 1 else f"doc{doc_idx:02d}_page_"
        safe_label_name = rel_name.replace("[", "【").replace("]", "】")
        doc_label = f"招标文件《{safe_label_name}》" if len(doc_files) > 1 else "招标文件"

        if sfx == ".pdf":
            shutil.copy2(doc_p, doc_pdf)
        elif sfx == ".docx":
            convert_docx_to_paginated_pdf(doc_p, None, doc_pdf)
        elif sfx == ".doc":
            soffice_bin = resolve_soffice_bin()
            if soffice_bin:
                convert_docx_to_paginated_pdf(doc_p, None, doc_pdf)
            else:
                from scoring.doc_parser import parse_legacy_doc

                res = parse_legacy_doc(doc_p)
                all_md_sections.append(f"# === 招标材料 {doc_idx}: {rel_name} ===\n\n{res['text']}")
                rendered_docs_meta.append({"doc_index": doc_idx, "name": rel_name, "page_count": 1, "page_prefix": None})
                total_pages_all += 1
                continue

        part_md = out_dir / f"_part_{doc_idx:02d}.md"
        pg_cnt = render_pdf_to_pages_and_md(
            doc_pdf,
            pages_dir,
            part_md,
            doc_label,
            page_file_prefix=page_prefix,
            scale=1.65,
        )
        all_md_sections.append(
            f"# === 招标材料 {doc_idx}/{len(doc_files)}：{rel_name}（共 {pg_cnt} 页，页图前缀 `{page_prefix}XXX.jpg`）===\n\n"
            + part_md.read_text(encoding="utf-8")
        )
        part_md.unlink(missing_ok=True)
        rendered_docs_meta.append(
            {
                "doc_index": doc_idx,
                "name": rel_name,
                "pdf_file": doc_pdf.name,
                "page_count": pg_cnt,
                "page_prefix": page_prefix,
            }
        )
        total_pages_all += pg_cnt

    shutil.rmtree(unpack_dir, ignore_errors=True)
    for leftover_pdf in out_dir.glob("tender*.pdf"):
        leftover_pdf.unlink(missing_ok=True)
    md_path = out_dir / "tender_pages.md"
    md_path.write_text("\n\n".join(all_md_sections), encoding="utf-8")

    manifest = {
        "source_files": source_hashes,
        "source_sha256": combined_sha,
        "rendered_documents": rendered_docs_meta,
        "rendered_page_count": total_pages_all,
        "tender_pages_md": "tender_pages.md",
        "rendered_pages_dir": "pages",
    }
    (out_dir / "tender_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


import hashlib  # noqa: E402


def prepare_anonymous_submission(
    src_docx: Path,
    redaction_json: Path,
    out_dir: Path,
) -> dict[str, Any]:
    """对单份参评 .docx 完成无痕物理脱敏、图表解包、A4 分页渲染与目录相对偏移校准。
    注意：out_dir 内所有文件名与页眉均为 100% 中性名（不含任何 ANON-XX 编号与厂商哈希），返回 manifest 由外层独立保管。
    """
    _ensure_local_file(src_docx)
    out_dir.mkdir(parents=True, exist_ok=True)
    orig_sha = sha256_file(src_docx)
    brand_pats, disc_pats, repl = load_brand_redactor(redaction_json)
    placeholder_pats, placeholder_repl = _load_placeholder_redactor(redaction_json)

    pages_dir = out_dir / "pages"
    pages_md_path = out_dir / "submission_pages.md"
    media_dir = out_dir / "media"

    # 在与沙盒 out_dir 完全隔离的临时工作目录中完成 .docx 清洗与 PDF 转换，避免向沙盒暴露 OpenXML 生成器结构指纹
    with tempfile.TemporaryDirectory(prefix="bb_doc_work_") as work_tmp:
        work_root = Path(work_tmp)
        scrubbed_docx = work_root / "submission.docx"
        xml_redaction_hits, lrpb_count = create_scrubbed_docx(
            src_docx,
            scrubbed_docx,
            brand_pats,
            disc_pats,
            repl,
            placeholder_pats=placeholder_pats,
            placeholder_repl=placeholder_repl,
        )
        scrubbed_docx_sha = sha256_file(scrubbed_docx)

        # 1) OpenXML 无损结构化文本（二次正则兜底）
        parsed = parse_docx(scrubbed_docx)
        clean_struct_text, extra_hits = scrub_text(
            parsed["text"], brand_pats, disc_pats, repl, placeholder_pats, placeholder_repl
        )
        (out_dir / "submission_structured.md").write_text(clean_struct_text, encoding="utf-8")

        # 2) 提取重编码脱元数据的内嵌图表与目录诊断
        html_str, media_records, toc_diag = _extract_docx_rich_dom_and_media(scrubbed_docx, media_dir)
        html_path = work_root / "_print_view.html"
        html_path.write_text(html_str, encoding="utf-8")

        # 3) 渲染固定页码 A4 PDF 与高清页图（~120 DPI）
        pdf_path = work_root / "submission.pdf"
        pdf_engine = convert_docx_to_paginated_pdf(scrubbed_docx, html_path, pdf_path)

        rendered_pages = render_pdf_to_pages_and_md(
            pdf_path,
            pages_dir,
            pages_md_path,
            "参评标书",
            page_file_prefix="page_",
            scale=1.65,
        )

    # 二次兜底：确保 PDF 提取出的逐页文本同样 100% 过一遍品牌脱敏器，并执行中文字体完整度 + 零品牌/免责页前置硬断言（0 Token 止损）
    raw_pages_md = pages_md_path.read_text(encoding="utf-8")
    clean_pages_md, pdf_hits = scrub_text(
        raw_pages_md, brand_pats, disc_pats, repl, placeholder_pats, placeholder_repl
    )
    if pdf_hits > 0:
        pages_md_path.write_text(clean_pages_md, encoding="utf-8")
    cjk_render_stats = assert_pdf_cjk_render_integrity(clean_struct_text, clean_pages_md, label=src_docx.name)

    for chk_name, chk_txt in (("submission_structured.md", clean_struct_text), ("submission_pages.md", clean_pages_md)):
        for bp in brand_pats:
            m_b = bp.search(chk_txt)
            if m_b:
                raise RuntimeError(f"[预处理前置脱敏拦截] {src_docx.name} -> {chk_name} 仍残留品牌词: {m_b.group(0)}")
        for ln in chk_txt[:1800].splitlines():
            if DISCLAIMER_HEADER_RE.match(ln.strip()):
                raise RuntimeError(f"[预处理前置免责页拦截] {src_docx.name} -> {chk_name} 前部残留平台免责声明标题: {ln.strip()}")

    # 4) 动态识别目录结束页并进行全量标题页码映射与单调性/重排比例诊断（不截断 120 条，扫描上限扩展至前 30 页以覆盖长目录）
    page_blocks: list[tuple[int, str]] = []
    for m in re.finditer(
        r"=== \[参评标书 第 (\d+) 页 / 共 \d+ 页\] ===\n(.*?)(?=(?:\n\n=== \[参评标书)|\Z)",
        clean_pages_md,
        re.S,
    ):
        page_blocks.append((int(m.group(1)), m.group(2)))

    # 识别目录覆盖页区间（连续包含多行“标题...页码”或“目录”字样的前序页，上限前 30 页）
    toc_end_page = 1
    toc_line_pat = re.compile(r".+(?:[\.·…]{2,}|\t|\s{2,})\d+\s*$", re.M)
    for pno, ptxt in page_blocks[:30]:
        toc_like_lines = len(toc_line_pat.findall(ptxt))
        if "目录" in re.sub(r"\s+", "", ptxt[:160]) or toc_like_lines >= 4:
            toc_end_page = pno

    compact_pages = [(pno, re.sub(r"\s+", "", ptxt)) for pno, ptxt in page_blocks]

    def locate_heading_page(title: str) -> int | None:
        key = re.sub(r"\s+", "", title)
        if len(key) < 3:
            return None
        body_hits = [pno for pno, ctxt in compact_pages if pno > toc_end_page and key in ctxt]
        if body_hits:
            return body_hits[0]
        any_hits = [pno for pno, ctxt in compact_pages if key in ctxt]
        return any_hits[0] if any_hits else None

    heading_page_lookup: dict[str, int] = {}
    for h in toc_diag["actual_headings"]:
        rp = locate_heading_page(h["title"])
        h["rendered_pdf_page"] = rp
        norm_t = re.sub(r"\s+", "", h["title"])
        if rp is not None and norm_t not in heading_page_lookup:
            heading_page_lookup[norm_t] = rp

    ratios: list[float] = []
    non_monotonic_jumps: list[dict[str, Any]] = []
    prev_claimed: int | None = None
    prev_rendered: int | None = None
    matched_toc_count = 0
    for te in toc_diag["toc_entries"]:
        norm_ct = re.sub(r"\s+", "", te["claimed_title"])
        rp = heading_page_lookup.get(norm_ct) or locate_heading_page(te["claimed_title"])
        te["rendered_pdf_page"] = rp
        cp = te["claimed_page"]
        if cp and rp:
            matched_toc_count += 1
            if cp > 0:
                ratios.append(rp / cp)
            if prev_claimed is not None and prev_rendered is not None:
                if (cp > prev_claimed and rp < prev_rendered) or (cp == prev_claimed and abs(rp - prev_rendered) > 3):
                    non_monotonic_jumps.append(
                        {
                            "title": te["claimed_title"],
                            "claimed_page": cp,
                            "rendered_pdf_page": rp,
                            "prev_claimed": prev_claimed,
                            "prev_rendered": prev_rendered,
                        }
                    )
            prev_claimed, prev_rendered = cp, rp

    toc_diag["pdf_layout_engine"] = pdf_engine
    toc_diag["orig_docx_has_saved_page_breaks"] = lrpb_count > 0
    toc_diag["detected_toc_end_page"] = toc_end_page
    toc_diag["rendered_total_pages"] = rendered_pages
    toc_diag["pagination_alignment_note"] = (
        "注意：参评软件导出的原始 .docx 未保存 Microsoft Word 固有分页符（lastRenderedPageBreak=0），"
        f"当前 PDF 页码由无头排版引擎（{pdf_engine}）按开源中文字体实时排版生成。"
        "若目录声称页码与当前渲染页码呈同方向单调比例缩放（无顺序倒挂、无缺章断链），属于跨排版引擎/字体行距差异导致的统一重分页偏移，严禁据此误判为投标人目录索引指错；"
        "仅当出现目录未更新无页码、未定义书签报错、章节顺序倒挂跳跃、或按标题检索全书确实缺失对应章节内容时，方认定为查阅问题或漏答。"
    )
    toc_diag["matched_toc_entries_count"] = matched_toc_count
    toc_diag["median_rendered_to_claimed_page_ratio"] = round(statistics.median(ratios), 3) if ratios else None
    toc_diag["non_monotonic_page_order_inversions"] = non_monotonic_jumps[:30]

    (out_dir / "media_index.json").write_text(json.dumps(media_records, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "toc_diagnostics.json").write_text(json.dumps(toc_diag, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "scrubbed_docx": "submission.docx",
        "scrubbed_docx_sha256": scrubbed_docx_sha,
        "rendered_pdf": "submission.pdf",
        "pdf_layout_engine": pdf_engine,
        "orig_last_rendered_page_breaks": lrpb_count,
        "rendered_page_count": rendered_pages,
        "extracted_media_count": len(media_records),
        "paragraph_count": parsed["manifest"].get("paragraph_count", 0),
        "table_count": parsed["manifest"].get("table_count", 0),
        "structured_char_count": len(clean_struct_text),
        "cjk_render_integrity": cjk_render_stats,
        "redaction_hit_count": xml_redaction_hits + extra_hits + pdf_hits,
        "orig_submission_sha256": orig_sha,
    }


if __name__ == "__main__":
    print("doc_prep v2 hardened module loaded. soffice =", resolve_soffice_bin())
