#!/usr/bin/env python3
"""纯物理文档预处理模块（零评标业务判断）：
1. 解包并分页渲染招标材料（tender_pages.md + pages/*.jpg）；
2. 对参评 .docx 物理剥离前置平台免责页、隐藏/微缩/白底近白字、品牌词水印与图片元数据；
3. 经 LibreOffice 无头排版生成固定页码 PDF、高清页图与结构化文本，校验 CJK 字体完整度。
"""

from __future__ import annotations

import hashlib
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
    compute_tender_bundle_sha256,
    parse_docx,
    parse_legacy_doc,
    sha256_file,
)

W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
A_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
R_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
V_NS = "{urn:schemas-microsoft-com:vml}"
MC_NS = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
XML_NS = "{http://www.w3.org/XML/1998/namespace}"

for _pfx, _uri in (
    ("", "http://schemas.openxmlformats.org/package/2006/relationships"),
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

DISCLAIMER_HEADER_RE = re.compile(
    r"^[【《\[\(（\s]*(?:重要提示(?:与|及)?|特别提示(?:与|及)?)?(?:免责声明|AI\s*生成合成内容标识|AI\s*辅助生成须知|AI\s*生成(?:内容)?须知)[】》\]\)）\s]*$",
    re.I,
)
DISCLAIMER_BODY_HINT_RE = re.compile(
    r"(?:免责|AI\s*模型|AI\s*辅助|AI\s*生成|人工智能生成合成|参考初稿|法律意见|要约或承诺|责任限制|知识产权承诺与风险|不担保准确性|修改或终止服务)",
    re.I,
)
CHAPTER_START_RE = re.compile(r"^(?:目\s*录|第[一二三四五六七八九十百0-9]+[章节部篇]|一、|1[\.、]\s*\S)")
DARK_BG_HINT_RE = re.compile(r"^[0-9a-fA-F]{6}$")


def load_brand_redactor(
    redaction_json: Path,
) -> tuple[list[re.Pattern[str]], list[re.Pattern[str]], str]:
    cfg = json.loads(redaction_json.read_text(encoding="utf-8"))
    brand_pats = [re.compile(p, re.I) for p in cfg.get("brand_patterns", [])]
    disc_pats = [re.compile(p, re.I) for p in cfg.get("platform_disclaimer_block_patterns", [])]
    repl = str(cfg.get("replacement_token") or "[参评标书生成系统]")
    return brand_pats, disc_pats, repl


def _load_placeholder_redactor(redaction_json: Path) -> tuple[list[re.Pattern[str]], str]:
    cfg = json.loads(redaction_json.read_text(encoding="utf-8"))
    pats = [re.compile(p, re.I) for p in cfg.get("placeholder_company_patterns", [])]
    repl = str(cfg.get("placeholder_company_replacement") or "[投标人名称]")
    return pats, repl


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
    for bp in brand_pats:
        out, n = bp.subn(repl, out)
        hits += n
    for pp in placeholder_pats or []:
        out, n = pp.subn(placeholder_repl, out)
        hits += n
    return out, hits


def _is_dark_hex(val: str | None) -> bool:
    if not val or not DARK_BG_HINT_RE.match(val):
        return False
    r, g, b = int(val[0:2], 16), int(val[2:4], 16), int(val[4:6], 16)
    return (0.299 * r + 0.587 * g + 0.114 * b) < 160


def _is_near_white_hex(val: str | None) -> bool:
    if not val or not DARK_BG_HINT_RE.match(val):
        return False
    r, g, b = int(val[0:2], 16), int(val[2:4], 16), int(val[4:6], 16)
    return min(r, g, b) >= 242


def _has_dark_shading(el: ET.Element | None) -> bool:
    if el is None:
        return False
    for shd in el.findall(f".//{W_NS}shd"):
        fill = (shd.get(f"{W_NS}fill") or "").strip()
        if fill and fill.lower() not in {"auto", "ffffff"} and _is_dark_hex(fill):
            return True
    return False


def _is_hidden_run(r_el: ET.Element, dark_bg: bool) -> bool:
    rpr = r_el.find(f"{W_NS}rPr")
    if rpr is None:
        return False
    for tag in ("vanish", "webHidden"):
        el = rpr.find(f"{W_NS}{tag}")
        if el is not None and (el.get(f"{W_NS}val") or "true").lower() not in {"0", "false"}:
            return True
    for sz_tag in ("sz", "szCs"):
        sz_el = rpr.find(f"{W_NS}{sz_tag}")
        if sz_el is not None:
            try:
                if int(sz_el.get(f"{W_NS}val") or "20") < 10:  # < 5pt
                    return True
            except ValueError:
                pass
    if not dark_bg:
        col_el = rpr.find(f"{W_NS}color")
        if col_el is not None and _is_near_white_hex((col_el.get(f"{W_NS}val") or "").strip()):
            if not _has_dark_shading(rpr):
                return True
    return False


def _strip_front_disclaimer_blocks(body: ET.Element) -> int:
    children = list(body)
    disc_start: int | None = None
    nonempty_before = 0
    for idx, ch in enumerate(children[:85]):
        if ch.tag == f"{W_NS}sectPr":
            break
        txt = "".join(t.text or "" for t in ch.iter(f"{W_NS}t")).strip()
        if not txt:
            continue
        if DISCLAIMER_HEADER_RE.match(txt):
            disc_start = idx
            break
        if CHAPTER_START_RE.match(txt):
            break
        nonempty_before += 1
        if nonempty_before > 18:
            break
    if disc_start is None:
        return 0
    disc_end = disc_start
    for idx in range(disc_start + 1, min(len(children), disc_start + 50)):
        ch = children[idx]
        if ch.tag == f"{W_NS}sectPr":
            break
        txt = "".join(t.text or "" for t in ch.iter(f"{W_NS}t")).strip()
        if txt and CHAPTER_START_RE.match(txt) and not DISCLAIMER_BODY_HINT_RE.search(txt):
            break
        disc_end = idx
        if any(br.get(f"{W_NS}type") == "page" for br in ch.findall(f".//{W_NS}br")):
            break
    removed = 0
    for el in children[disc_start : disc_end + 1]:
        body.remove(el)
        removed += 1
    return removed


def _scrub_xml_part(
    xml_bytes: bytes,
    brand_pats: list[re.Pattern[str]],
    disc_pats: list[re.Pattern[str]],
    repl: str,
    placeholder_pats: list[re.Pattern[str]],
    placeholder_repl: str,
    *,
    is_main_doc: bool = False,
    is_header_footer: bool = False,
) -> tuple[bytes, int, int]:
    raw_txt = xml_bytes.decode("utf-8", errors="ignore")
    lrpb_cnt = raw_txt.count("lastRenderedPageBreak")
    root = ET.fromstring(xml_bytes)
    hits = 0

    if is_main_doc:
        body = root.find(f"{W_NS}body")
        if body is not None:
            hits += _strip_front_disclaimer_blocks(body)

    # 剥离修订删除节点与批注锚点；页眉页脚剥离图片水印
    drop_tags = {f"{W_NS}del", f"{W_NS}moveFrom", f"{W_NS}commentRangeStart", f"{W_NS}commentRangeEnd", f"{W_NS}commentReference"}
    if is_header_footer:
        drop_tags |= {f"{W_NS}drawing", f"{W_NS}pict"}
    for parent in root.iter():
        for ch in list(parent):
            if ch.tag in drop_tags:
                parent.remove(ch)

    # 剥离隐藏/微缩/白底近白字（保护深色表头单元格反白字）
    parent_map = {c: p for p in root.iter() for c in p}
    for p_el in root.iter(f"{W_NS}p"):
        dark_bg = _has_dark_shading(p_el.find(f"{W_NS}pPr"))
        cur = parent_map.get(p_el)
        while cur is not None and not dark_bg:
            if cur.tag in {f"{W_NS}tc", f"{W_NS}tr", f"{W_NS}tbl"}:
                dark_bg = _has_dark_shading(cur.find(f"{W_NS}tcPr")) or _has_dark_shading(cur.find(f"{W_NS}tblPr"))
                if cur.tag == f"{W_NS}tbl":
                    break
            cur = parent_map.get(cur)
        for container in [p_el] + [
            x for x in p_el.iter()
            if x.tag in {f"{W_NS}hyperlink", f"{W_NS}ins", f"{W_NS}fldSimple", f"{W_NS}sdtContent", f"{W_NS}smartTag"}
        ]:
            for r_el in list(container):
                if r_el.tag == f"{W_NS}r" and _is_hidden_run(r_el, dark_bg):
                    container.remove(r_el)
                    hits += 1

    # 跨 run 拼接清洗每个段落文本与域代码
    for p_el in root.iter(f"{W_NS}p"):
        t_nodes = [n for n in p_el.iter() if n.tag == f"{W_NS}t"]
        if not t_nodes:
            continue
        joined = "".join(n.text or "" for n in t_nodes)
        cleaned, n_hit = scrub_text(joined, brand_pats, disc_pats, repl, placeholder_pats, placeholder_repl)
        if n_hit > 0:
            hits += n_hit
            t_nodes[0].text = cleaned
            t_nodes[0].set(f"{XML_NS}space", "preserve")
            for extra in t_nodes[1:]:
                extra.text = ""
    for el in root.iter():
        if el.tag == f"{W_NS}instrText" and el.text:
            el.text, n_hit = scrub_text(el.text, brand_pats, disc_pats, repl, placeholder_pats, placeholder_repl)
            hits += n_hit
        for k, v in list(el.attrib.items()):
            if k.endswith("Ignorable"):
                del el.attrib[k]
                continue
            if v:
                nv, n_hit = scrub_text(v, brand_pats, disc_pats, repl, placeholder_pats, placeholder_repl)
                if n_hit:
                    el.attrib[k] = nv
                    hits += n_hit

    return ET.tostring(root, encoding="utf-8", xml_declaration=True), hits, lrpb_cnt


def _reencode_clean_image_bytes(raw: bytes, ext: str) -> bytes:
    try:
        from PIL import Image  # type: ignore

        with Image.open(io.BytesIO(raw)) as im:
            im.load()
            buf = io.BytesIO()
            low = ext.lower()
            if low in {".jpg", ".jpeg"}:
                im.convert("RGB").save(buf, format="JPEG", quality=92)
            else:
                mode = "RGBA" if ("A" in im.getbands() or im.mode == "P") else "RGB"
                im.convert(mode).save(buf, format="PNG")
            return buf.getvalue()
    except Exception:
        return raw


def create_scrubbed_docx(
    src_docx: Path,
    dst_docx: Path,
    brand_pats: list[re.Pattern[str]],
    disc_pats: list[re.Pattern[str]],
    repl: str,
    placeholder_pats: list[re.Pattern[str]] | None = None,
    placeholder_repl: str = "[投标人名称]",
) -> tuple[int, int]:
    total_hits = 0
    lrpb_count = 0
    drop_prefixes = ("customXml/", "docProps/thumbnail", "word/comments")
    with zipfile.ZipFile(src_docx, "r") as zin, zipfile.ZipFile(dst_docx, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            fn = item.filename
            if any(fn.startswith(dp) for dp in drop_prefixes):
                continue
            data = zin.read(fn)
            if fn == "docProps/core.xml":
                data = (
                    b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                    b'<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
                    b'xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:creator>Anonymous</dc:creator></cp:coreProperties>'
                )
            elif fn == "docProps/app.xml":
                data = (
                    b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                    b'<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
                    b"<Application>Office</Application></Properties>"
                )
            elif fn.endswith(".rels"):
                try:
                    rroot = ET.fromstring(data)
                    removed_rel = False
                    for rel in list(rroot):
                        tgt = rel.get("Target") or ""
                        if "customXml" in tgt or (rel.get("TargetMode") == "External" and any(bp.search(tgt) for bp in brand_pats)):
                            rroot.remove(rel)
                            removed_rel = True
                    if removed_rel:
                        data = ET.tostring(rroot, encoding="utf-8", xml_declaration=True)
                except Exception:
                    pass
            elif fn.startswith("word/") and fn.endswith(".xml") and fn != "word/styles.xml":
                try:
                    data, h, lr = _scrub_xml_part(
                        data,
                        brand_pats,
                        disc_pats,
                        repl,
                        placeholder_pats or [],
                        placeholder_repl,
                        is_main_doc=(fn == "word/document.xml"),
                        is_header_footer=("header" in fn or "footer" in fn),
                    )
                    total_hits += h
                    if fn == "word/document.xml":
                        lrpb_count = lr
                except Exception:
                    pass
            elif fn.startswith("word/media/"):
                sfx = Path(fn).suffix.lower()
                if sfx in {".jpg", ".jpeg", ".png", ".webp"}:
                    data = _reencode_clean_image_bytes(data, sfx)
            zout.writestr(fn, data)
    return total_hits, lrpb_count


def resolve_soffice_bin() -> str | None:
    for cand in (
        os.environ.get("SOFFICE_BIN", "").strip(),
        shutil.which("soffice"),
        shutil.which("libreoffice"),
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    ):
        if cand and Path(cand).is_file():
            return cand
    return None


def _build_soffice_env() -> dict[str, str]:
    env = dict(os.environ)
    if env.get("FONTCONFIG_FILE"):
        return env
    if sys.platform == "darwin":
        fc_root = Path(tempfile.gettempdir()).resolve() / "bidbench_lo_fontconfig_v1"
        (fc_root / "cache").mkdir(parents=True, exist_ok=True)
        fc_conf = fc_root / "fonts.conf"
        conf_xml = (
            '<?xml version="1.0"?><!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd"><fontconfig>'
            "<dir>/System/Library/Fonts</dir><dir>/System/Library/Fonts/Supplemental</dir><dir>/Library/Fonts</dir>"
            f"<cachedir>{fc_root / 'cache'}</cachedir>"
            '<match target="pattern"><edit name="family" mode="prepend" binding="strong">'
            "<string>Songti SC</string><string>PingFang SC</string><string>Arial Unicode MS</string>"
            "</edit></match></fontconfig>"
        )
        fc_conf.write_text(conf_xml, encoding="utf-8")
        env["FONTCONFIG_FILE"] = str(fc_conf)
    elif sys.platform.startswith("linux") and Path("/etc/fonts/fonts.conf").is_file():
        fc_root = Path(tempfile.gettempdir()).resolve() / "bidbench_lo_linux_fc_v1"
        (fc_root / "cache").mkdir(parents=True, exist_ok=True)
        fc_conf = fc_root / "fonts.conf"
        aliases = [
            ("SimSun", ["Noto Serif CJK SC", "Noto Sans CJK SC", "WenQuanYi Zen Hei"]),
            ("宋体", ["Noto Serif CJK SC", "Noto Sans CJK SC", "WenQuanYi Zen Hei"]),
            ("FangSong", ["Noto Serif CJK SC", "Noto Sans CJK SC", "WenQuanYi Zen Hei"]),
            ("仿宋", ["Noto Serif CJK SC", "Noto Sans CJK SC", "WenQuanYi Zen Hei"]),
            ("仿宋_GB2312", ["Noto Serif CJK SC", "Noto Sans CJK SC", "WenQuanYi Zen Hei"]),
            ("KaiTi", ["Noto Serif CJK SC", "Noto Sans CJK SC", "WenQuanYi Zen Hei"]),
            ("楷体", ["Noto Serif CJK SC", "Noto Sans CJK SC", "WenQuanYi Zen Hei"]),
            ("Microsoft YaHei", ["Noto Sans CJK SC", "WenQuanYi Micro Hei", "WenQuanYi Zen Hei"]),
            ("微软雅黑", ["Noto Sans CJK SC", "WenQuanYi Micro Hei", "WenQuanYi Zen Hei"]),
            ("SimHei", ["Noto Sans CJK SC", "WenQuanYi Zen Hei"]),
            ("黑体", ["Noto Sans CJK SC", "WenQuanYi Zen Hei"]),
        ]
        alias_xml = "".join(
            f"<alias><family>{fam}</family><prefer>"
            + "".join(f"<family>{p}</family>" for p in prefs)
            + "</prefer></alias>"
            for fam, prefs in aliases
        )
        conf_xml = (
            '<?xml version="1.0"?><!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd"><fontconfig>'
            '<include ignore_missing="yes">/etc/fonts/fonts.conf</include>'
            f"<cachedir>{fc_root / 'cache'}</cachedir>{alias_xml}"
            '<match target="pattern"><edit name="family" mode="append" binding="strong">'
            "<string>Noto Sans CJK SC</string><string>Noto Serif CJK SC</string>"
            "<string>WenQuanYi Zen Hei</string><string>WenQuanYi Micro Hei</string>"
            "</edit></match></fontconfig>"
        )
        fc_conf.write_text(conf_xml, encoding="utf-8")
        env["FONTCONFIG_FILE"] = str(fc_conf)
    return env


def convert_docx_to_paginated_pdf(src_doc: Path, out_pdf: Path) -> str:
    soffice = resolve_soffice_bin()
    if not soffice:
        raise RuntimeError(f"未检测到 LibreOffice (soffice)，无法转换 PDF: {src_doc.name}")
    last_err: Exception | None = None
    for attempt in (1, 2):
        with tempfile.TemporaryDirectory(prefix="bb_lo_") as td:
            out_dir = Path(td).resolve() / "pdf"
            out_dir.mkdir(parents=True, exist_ok=True)
            prof_uri = (Path(td).resolve() / f"prof_{attempt}").as_uri()
            try:
                subprocess.run(
                    [
                        soffice,
                        f"-env:UserInstallation={prof_uri}",
                        "--headless",
                        "--norestore",
                        "--nodefault",
                        "--convert-to",
                        "pdf",
                        "--outdir",
                        str(out_dir),
                        str(src_doc.resolve()),
                    ],
                    env=_build_soffice_env(),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=600,
                    check=True,
                )
                pdfs = list(out_dir.glob("*.pdf"))
                if pdfs and pdfs[0].stat().st_size > 100:
                    shutil.copy2(pdfs[0], out_pdf)
                    return "libreoffice"
            except Exception as exc:
                last_err = exc
    raise RuntimeError(f"LibreOffice 转换 PDF 失败 ({src_doc.name}): {last_err}")


def render_pdf_to_pages_and_md(
    pdf_path: Path,
    pages_dir: Path,
    md_out_path: Path,
    label_prefix: str,
    page_file_prefix: str = "page_",
    dpi: int = 120,
) -> int:
    from pypdf import PdfReader  # type: ignore

    pages_dir.mkdir(parents=True, exist_ok=True)
    reader = PdfReader(str(pdf_path))
    total = len(reader.pages)
    chunks: list[str] = []
    for idx, pg in enumerate(reader.pages, 1):
        txt = (pg.extract_text() or "").strip()
        chunks.append(f"=== [{label_prefix} 第 {idx} 页 / 共 {total} 页] ===\n{txt}")
    md_out_path.write_text("\n\n".join(chunks), encoding="utf-8")

    pdftoppm = shutil.which("pdftoppm")
    if pdftoppm:
        prefix = pages_dir / "_raw_pg"
        subprocess.run(
            [pdftoppm, "-jpeg", "-jpegopt", "quality=82", "-r", str(dpi), str(pdf_path), str(prefix)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=600,
            check=True,
        )
        for img_p in sorted(pages_dir.glob("_raw_pg-*.jpg")):
            m = re.search(r"-(\d+)\.jpg$", img_p.name)
            if m:
                img_p.rename(pages_dir / f"{page_file_prefix}{int(m.group(1)):03d}.jpg")
        return total

    if sys.platform == "darwin" and shutil.which("swift"):
        swift_src = (
            "import Foundation\nimport PDFKit\nimport AppKit\n"
            "let args = CommandLine.arguments\n"
            "guard let doc = PDFDocument(url: URL(fileURLWithPath: args[1])) else { exit(2) }\n"
            "let outDir = URL(fileURLWithPath: args[2], isDirectory: true)\n"
            "let pfx = args[3]; let scale = CGFloat(Double(args[4]) ?? 1.65)\n"
            "for i in 0..<doc.pageCount {\n"
            "  guard let pg = doc.page(at: i) else { continue }\n"
            "  let r = pg.bounds(for: .mediaBox)\n"
            "  let w = max(1, Int(r.width * scale)), h = max(1, Int(r.height * scale))\n"
            "  guard let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: w, pixelsHigh: h, bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0) else { continue }\n"
            "  NSGraphicsContext.saveGraphicsState()\n"
            "  NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)\n"
            "  NSColor.white.setFill(); NSRect(x: 0, y: 0, width: w, height: h).fill()\n"
            "  if let ctx = NSGraphicsContext.current?.cgContext {\n"
            "    ctx.scaleBy(x: scale, y: scale); ctx.translateBy(x: -r.origin.x, y: -r.origin.y)\n"
            "    pg.draw(with: .mediaBox, to: ctx)\n"
            "  }\n"
            "  NSGraphicsContext.restoreGraphicsState()\n"
            "  if let jpg = rep.representation(using: .jpeg, properties: [.compressionFactor: 0.82]) {\n"
            "    try? jpg.write(to: outDir.appendingPathComponent(String(format: \"%@%03d.jpg\", pfx, i + 1)))\n"
            "  }\n"
            "}\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".swift", delete=False, encoding="utf-8") as sf:
            sf.write(swift_src)
            s_path = Path(sf.name)
        try:
            subprocess.run(
                ["swift", str(s_path), str(pdf_path), str(pages_dir), page_file_prefix, f"{dpi / 72.0:.2f}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=600,
                check=True,
            )
            return total
        finally:
            s_path.unlink(missing_ok=True)

    raise RuntimeError("未检测到 pdftoppm（请安装 poppler / poppler-utils）。")


def assert_pdf_cjk_render_integrity(struct_text: str, pages_md_text: str, label: str = "submission") -> dict[str, Any]:
    cjk_re = re.compile(r"[\u4e00-\u9fff]")
    pure_body = re.sub(r"===\s*\[[^\]]*?第\s*\d+\s*页[^\]]*?\]\s*===", "", pages_md_text)
    s_chars = cjk_re.findall(struct_text)
    p_chars = cjk_re.findall(pure_body)
    s_tot, p_tot = len(s_chars), len(p_chars)
    s_dist, p_dist = len(set(s_chars)), len(set(p_chars))
    tot_ratio = round(p_tot / s_tot, 3) if s_tot else 1.0
    dist_ratio = round(p_dist / s_dist, 3) if s_dist else 1.0
    if s_tot >= 200 and (tot_ratio < 0.75 or dist_ratio < 0.80):
        raise RuntimeError(
            f"[中文字体渲染失真拦截] {label}: DOCX={s_tot}字({s_dist}去重), PDF={p_tot}字({p_dist}去重)"
        )
    return {
        "struct_cjk_total": s_tot,
        "pdf_cjk_total": p_tot,
        "cjk_total_ratio": tot_ratio,
        "struct_cjk_distinct": s_dist,
        "pdf_cjk_distinct": p_dist,
        "cjk_distinct_ratio": dist_ratio,
    }


def _extract_media_and_toc(scrubbed_docx: Path, media_dir: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    media_dir.mkdir(parents=True, exist_ok=True)
    media_records: list[dict[str, Any]] = []
    toc_entries: list[dict[str, Any]] = []
    actual_headings: list[dict[str, Any]] = []
    toc_warnings: list[str] = []

    with zipfile.ZipFile(scrubbed_docx, "r") as zf:
        rels: dict[str, str] = {}
        if "word/_rels/document.xml.rels" in zf.namelist():
            for rel in ET.fromstring(zf.read("word/_rels/document.xml.rels")):
                rid, tgt = rel.get("Id"), rel.get("Target")
                if rid and tgt and rel.get("TargetMode") != "External":
                    clean = urllib.parse.unquote(tgt.replace("\\", "/")).lstrip("/")
                    rels[rid] = os.path.normpath(clean if clean.startswith("word/") else f"word/{clean}").replace("\\", "/")

        heading_styles: dict[str, int] = {}
        if "word/styles.xml" in zf.namelist():
            for st in ET.fromstring(zf.read("word/styles.xml")).findall(f"{W_NS}style"):
                sid = st.get(f"{W_NS}styleId")
                nm_el = st.find(f"{W_NS}name")
                nm = (nm_el.get(f"{W_NS}val") if nm_el is not None else "") or ""
                m = re.search(r"(?:heading|标题)\s*(\d+)", nm, re.I)
                if sid and m:
                    heading_styles[sid] = min(int(m.group(1)), 6)

        doc_bytes = zf.read("word/document.xml")
        raw_xml = doc_bytes.decode("utf-8", errors="ignore")
        if "错误！未定义书签" in raw_xml or "Error! Bookmark not defined" in raw_xml:
            toc_warnings.append("bookmark_not_defined")
        has_toc_field = "TOC " in raw_xml

        droot = ET.fromstring(doc_bytes)
        exported: dict[str, str] = {}
        img_cnt = 0
        last_txt = ""
        for p_idx, p_el in enumerate(droot.iter(f"{W_NS}p"), 1):
            txt = "".join(t.text or "" for t in p_el.iter(f"{W_NS}t")).strip()
            if txt:
                last_txt = txt
            ppr = p_el.find(f"{W_NS}pPr")
            pstyle = ""
            hlvl: int | None = None
            if ppr is not None:
                pst = ppr.find(f"{W_NS}pStyle")
                if pst is not None:
                    pstyle = pst.get(f"{W_NS}val") or ""
                    hlvl = heading_styles.get(pstyle)
            is_toc = bool(re.match(r"^toc\s*\d*", pstyle, re.I) or "目录" in pstyle)
            m_toc = re.match(r"^(.+?)(?:[\t\.·…]{2,}|\t|\s{2,})\s*(\d+)\s*$", txt)
            if (is_toc or (p_idx <= 450 and m_toc and not hlvl)) and txt:
                toc_entries.append(
                    {
                        "claimed_title": m_toc.group(1).strip() if m_toc else txt,
                        "claimed_page": int(m_toc.group(2)) if m_toc else None,
                    }
                )
            elif hlvl and txt:
                actual_headings.append({"level": hlvl, "title": txt})

            for node in p_el.iter():
                rid = node.get(f"{R_NS}embed") if node.tag == f"{A_NS}blip" else (
                    node.get(f"{R_NS}id") if node.tag == f"{V_NS}imagedata" else None
                )
                if not rid:
                    continue
                zp = rels.get(rid)
                if not zp or zp not in zf.namelist() or zp in exported:
                    continue
                img_cnt += 1
                ext = Path(zp).suffix.lower()
                norm_ext = ".jpg" if ext in {".jpg", ".jpeg"} else ".png"
                fname = f"IMG_{img_cnt:03d}{norm_ext}"
                out_p = media_dir / fname
                out_p.write_bytes(_reencode_clean_image_bytes(zf.read(zp), norm_ext))
                exported[zp] = f"media/{fname}"
                media_records.append({"image_id": f"IMG_{img_cnt:03d}", "file": f"media/{fname}", "context_before": last_txt[:140]})

    return media_records, {
        "has_word_toc_field": has_toc_field,
        "toc_warnings": toc_warnings,
        "toc_entry_count": len(toc_entries),
        "toc_entries": toc_entries,
        "actual_heading_count": len(actual_headings),
        "actual_headings": actual_headings,
    }


def prepare_tender_bundle(input_dir: Path, out_dir: Path) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    pages_dir = out_dir / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)
    combined_sha, source_hashes = compute_tender_bundle_sha256(input_dir)

    unpack_dir = out_dir / "_unpacked"
    if unpack_dir.exists():
        shutil.rmtree(unpack_dir)
    unpack_dir.mkdir(parents=True, exist_ok=True)

    doc_files: list[tuple[str, Path]] = []
    for p in sorted(input_dir.rglob("*")):
        if not p.is_file() or p.name.startswith("."):
            continue
        sfx = p.suffix.lower()
        if sfx == ".zip":
            with zipfile.ZipFile(p, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir() or "__MACOSX" in info.filename:
                        continue
                    fname = info.filename
                    if not (info.flag_bits & 0x800):
                        try:
                            fname = fname.encode("cp437").decode("gbk")
                        except Exception:
                            pass
                    if Path(fname).suffix.lower() in {".pdf", ".docx", ".doc"}:
                        dst = unpack_dir / Path(fname).name
                        dst.write_bytes(zf.read(info.filename))
                        doc_files.append((f"{p.name}/{Path(fname).name}", dst))
        elif sfx in {".pdf", ".docx", ".doc"}:
            doc_files.append((p.relative_to(input_dir).as_posix(), p))

    if not doc_files:
        raise RuntimeError(f"招标目录未找到任何 PDF/DOCX/DOC 文档: {input_dir}")

    sections: list[str] = []
    rendered_meta: list[dict[str, Any]] = []
    total_pages = 0
    for idx, (rel_name, doc_p) in enumerate(doc_files, 1):
        prefix = f"doc{idx:02d}_page_" if len(doc_files) > 1 else "page_"
        tmp_pdf = out_dir / f"_tender_{idx:02d}.pdf"
        sfx = doc_p.suffix.lower()
        if sfx == ".pdf":
            shutil.copy2(doc_p, tmp_pdf)
        elif sfx in {".docx", ".doc"}:
            if resolve_soffice_bin():
                convert_docx_to_paginated_pdf(doc_p, tmp_pdf)
            else:
                res = parse_docx(doc_p) if sfx == ".docx" else parse_legacy_doc(doc_p)
                sections.append(f"# === 招标材料 {idx}: {rel_name} ===\n\n{res['text']}")
                rendered_meta.append({"doc_index": idx, "name": rel_name, "page_count": 1, "page_prefix": None})
                total_pages += 1
                continue
        part_md = out_dir / f"_part_{idx:02d}.md"
        safe_name = rel_name.replace("[", "【").replace("]", "】")
        lbl = f"招标文件《{safe_name}》" if len(doc_files) > 1 else "招标文件"
        pg_cnt = render_pdf_to_pages_and_md(tmp_pdf, pages_dir, part_md, lbl, page_file_prefix=prefix)
        sections.append(f"# === 招标材料 {idx}/{len(doc_files)}：{rel_name}（共 {pg_cnt} 页，页图前缀 `{prefix}XXX.jpg`）===\n\n{part_md.read_text(encoding='utf-8')}")
        part_md.unlink(missing_ok=True)
        tmp_pdf.unlink(missing_ok=True)
        rendered_meta.append({"doc_index": idx, "name": rel_name, "page_count": pg_cnt, "page_prefix": prefix})
        total_pages += pg_cnt

    shutil.rmtree(unpack_dir, ignore_errors=True)
    (out_dir / "tender_pages.md").write_text("\n\n".join(sections), encoding="utf-8")
    manifest = {
        "source_files": source_hashes,
        "source_sha256": combined_sha,
        "rendered_documents": rendered_meta,
        "rendered_page_count": total_pages,
        "tender_pages_md": "tender_pages.md",
        "rendered_pages_dir": "pages",
    }
    (out_dir / "tender_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def prepare_anonymous_submission(src_docx: Path, redaction_json: Path, out_dir: Path) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    orig_sha = sha256_file(src_docx)
    brand_pats, disc_pats, repl = load_brand_redactor(redaction_json)
    ph_pats, ph_repl = _load_placeholder_redactor(redaction_json)

    pages_dir = out_dir / "pages"
    pages_md_path = out_dir / "submission_pages.md"
    media_dir = out_dir / "media"

    with tempfile.TemporaryDirectory(prefix="bb_doc_") as td:
        wroot = Path(td)
        scrubbed_docx = wroot / "submission.docx"
        xml_hits, lrpb_cnt = create_scrubbed_docx(src_docx, scrubbed_docx, brand_pats, disc_pats, repl, ph_pats, ph_repl)
        scrubbed_sha = sha256_file(scrubbed_docx)

        parsed = parse_docx(scrubbed_docx)
        clean_struct, extra_hits = scrub_text(parsed["text"], brand_pats, disc_pats, repl, ph_pats, ph_repl)
        (out_dir / "submission_structured.md").write_text(clean_struct, encoding="utf-8")

        media_records, toc_diag = _extract_media_and_toc(scrubbed_docx, media_dir)
        pdf_path = wroot / "submission.pdf"
        pdf_engine = convert_docx_to_paginated_pdf(scrubbed_docx, pdf_path)
        rendered_pages = render_pdf_to_pages_and_md(pdf_path, pages_dir, pages_md_path, "参评标书", page_file_prefix="page_")

    clean_pages, pdf_hits = scrub_text(pages_md_path.read_text(encoding="utf-8"), brand_pats, disc_pats, repl, ph_pats, ph_repl)
    if pdf_hits:
        pages_md_path.write_text(clean_pages, encoding="utf-8")
    cjk_stats = assert_pdf_cjk_render_integrity(clean_struct, clean_pages, label=src_docx.name)

    for nm, txt in (("submission_structured.md", clean_struct), ("submission_pages.md", clean_pages)):
        for bp in brand_pats:
            m = bp.search(txt)
            if m:
                raise RuntimeError(f"[前置脱敏拦截] {src_docx.name} -> {nm} 残留品牌词: {m.group(0)}")
        for ln in txt[:1800].splitlines():
            if DISCLAIMER_HEADER_RE.match(ln.strip()):
                raise RuntimeError(f"[前置免责页拦截] {src_docx.name} -> {nm} 残留免责声明标题: {ln.strip()}")

    # 纯数值型目录页码偏移指标（零评标判断文案）
    page_blocks = [
        (int(m.group(1)), re.sub(r"\s+", "", m.group(2)))
        for m in re.finditer(r"=== \[参评标书 第 (\d+) 页 / 共 \d+ 页\] ===\n(.*?)(?=(?:\n\n=== \[参评标书)|\Z)", clean_pages, re.S)
    ]
    ratios: list[float] = []
    for te in toc_diag["toc_entries"]:
        key = re.sub(r"\s+", "", te["claimed_title"])
        rp = next((pno for pno, body in page_blocks if len(key) >= 3 and key in body), None)
        te["rendered_pdf_page"] = rp
        if te["claimed_page"] and rp:
            ratios.append(rp / te["claimed_page"])
    toc_diag["pdf_layout_engine"] = pdf_engine
    toc_diag["orig_docx_has_saved_page_breaks"] = lrpb_cnt > 0
    toc_diag["rendered_total_pages"] = rendered_pages
    toc_diag["median_rendered_to_claimed_page_ratio"] = round(statistics.median(ratios), 3) if ratios else None

    (out_dir / "media_index.json").write_text(json.dumps(media_records, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "toc_diagnostics.json").write_text(json.dumps(toc_diag, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "scrubbed_docx_sha256": scrubbed_sha,
        "pdf_layout_engine": pdf_engine,
        "rendered_page_count": rendered_pages,
        "extracted_media_count": len(media_records),
        "cjk_render_integrity": cjk_stats,
        "redaction_hit_count": xml_hits + extra_hits + pdf_hits,
        "orig_submission_sha256": orig_sha,
    }
