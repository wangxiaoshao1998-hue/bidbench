"""招标附件解析、评分页截图渲染与四条硬标准自动初审模块。

在 macOS 下优先使用系统原生 PDFKit（Swift）与 textutil：
- 对 PDF 逐页抽文字，自动定位「评分标准/评标办法」所在页并渲染为高清 PNG 预览图（用于全程录像实时展示）；
- 对 DOC/DOCX 通过 textutil 抽正文并定位原文摘录；
- 对 ZIP 自动解压检索内部主招标文档。
"""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import subprocess
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from config import MIN_TOTAL_BUDGET_YUAN, package_sort_key

PDF_HELPER_BIN = Path("/tmp/bidbench_pdf_inspector_v1")

SWIFT_PDF_SOURCE = r"""
import Foundation
import PDFKit
import AppKit

guard CommandLine.arguments.count >= 3 else {
    fputs("Usage: helper <pdf_path> <out_json> [preview_png_path]\n", stderr)
    exit(2)
}

let pdfPath = CommandLine.arguments[1]
let outJsonPath = CommandLine.arguments[2]
let previewPngPath = CommandLine.arguments.count >= 4 ? CommandLine.arguments[3] : nil

guard let doc = PDFDocument(url: URL(fileURLWithPath: pdfPath)) else {
    let err: [String: Any] = ["ok": false, "error": "cannot_open_pdf", "pageCount": 0, "pages": []]
    if let data = try? JSONSerialization.data(withJSONObject: err) {
        try? data.write(to: URL(fileURLWithPath: outJsonPath))
    }
    exit(0)
}

let pageCount = doc.pageCount
var pages: [[String: Any]] = []
var bestScorePageIdx: Int = 0
var bestScoreWeight: Int = -1

let scoreKeywords = ["评分标准", "评标办法", "评分细则", "评审标准", "综合评分", "打分标准", "分值构成"]
let techKeywords = ["技术方案", "技术标", "施工组织", "服务方案", "技术部分", "技术评审"]

for i in 0..<pageCount {
    let text = doc.page(at: i)?.string ?? ""
    pages.append(["page": i + 1, "text": text])
    var w = 0
    for kw in scoreKeywords { if text.contains(kw) { w += 3 } }
    for kw in techKeywords { if text.contains(kw) { w += 2 } }
    if text.contains("分") && (text.contains("100") || text.contains("满分") || text.contains("分值")) { w += 4 }
    if text.contains("目录") || text.contains("......") || text.contains("……") { w -= 4 }
    if w > bestScoreWeight {
        bestScoreWeight = w
        bestScorePageIdx = i
    }
}

var renderedPage: Int = 0
if let pngOut = previewPngPath, pageCount > 0, let page = doc.page(at: bestScorePageIdx) {
    let bounds = page.bounds(for: .mediaBox)
    let targetW: CGFloat = 900.0
    let scale = bounds.width > 0 ? (targetW / bounds.width) : 1.5
    let imgSize = NSSize(width: bounds.width * scale, height: bounds.height * scale)
    let img = NSImage(size: imgSize)
    img.lockFocus()
    NSColor.white.setFill()
    NSRect(origin: .zero, size: imgSize).fill()
    if let ctx = NSGraphicsContext.current?.cgContext {
        ctx.scaleBy(x: scale, y: scale)
        page.draw(with: .mediaBox, to: ctx)
    }
    img.unlockFocus()
    if let tiff = img.tiffRepresentation,
       let rep = NSBitmapImageRep(data: tiff),
       let pngData = rep.representation(using: .png, properties: [:]) {
        try? pngData.write(to: URL(fileURLWithPath: pngOut))
        renderedPage = bestScorePageIdx + 1
    }
}

let result: [String: Any] = [
    "ok": true,
    "pageCount": pageCount,
    "previewPage": renderedPage,
    "pages": pages
]
if let data = try? JSONSerialization.data(withJSONObject: result) {
    try? data.write(to: URL(fileURLWithPath: outJsonPath))
}
"""


def ensure_pdf_helper() -> Path:
    """编译一次原生 Swift PDFKit 辅助工具（后续每份 PDF 解析仅需 ~0.15 秒）。"""
    if PDF_HELPER_BIN.exists():
        return PDF_HELPER_BIN
    src = Path("/tmp/bidbench_pdf_inspector_v1.swift")
    src.write_text(SWIFT_PDF_SOURCE, encoding="utf-8")
    subprocess.run(
        ["swiftc", "-O", str(src), "-o", str(PDF_HELPER_BIN)],
        check=True,
        capture_output=True,
        text=True,
    )
    return PDF_HELPER_BIN


def extract_pdf_pages(pdf_path: Path, preview_png: Path | None = None) -> tuple[bool, int, int, list[dict[str, Any]]]:
    helper = ensure_pdf_helper()
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tmp:
        out_json = Path(tmp.name)
    try:
        cmd = [str(helper), str(pdf_path), str(out_json)]
        if preview_png is not None:
            cmd.append(str(preview_png))
        subprocess.run(cmd, check=True, timeout=60, capture_output=True)
        data = json.loads(out_json.read_text(encoding="utf-8"))
        return bool(data.get("ok")), int(data.get("pageCount", 0)), int(data.get("previewPage", 0)), data.get("pages", [])
    except Exception:
        return False, 0, 0, []
    finally:
        out_json.unlink(missing_ok=True)


def extract_doc_text(doc_path: Path) -> str:
    sfx = doc_path.suffix.lower()
    if sfx == ".docx":
        # 严格校验标准 OpenXML ZIP 与 word/document.xml 结构完整性，确保跨平台评分解析器 100% 可读
        try:
            with zipfile.ZipFile(doc_path, "r") as zf:
                if "word/document.xml" not in zf.namelist():
                    return ""
                root = ET.fromstring(zf.read("word/document.xml"))
        except Exception:
            return ""
        if shutil.which("textutil"):
            try:
                res = subprocess.run(
                    ["textutil", "-convert", "txt", "-stdout", str(doc_path)],
                    capture_output=True,
                    text=True,
                    timeout=45,
                )
                if res.returncode == 0 and res.stdout.strip():
                    return res.stdout
            except Exception:
                pass
        w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        return "\n".join(
            "".join(t.text for t in p.iter(f"{w_ns}t") if t.text)
            for p in root.iter(f"{w_ns}p")
        )

    for cmd in (
        (["textutil", "-convert", "txt", "-stdout", str(doc_path)] if shutil.which("textutil") else None),
        (["antiword", "-m", "UTF-8.txt", str(doc_path)] if shutil.which("antiword") else None),
    ):
        if not cmd:
            continue
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout
        except Exception:
            continue
    return ""


def pick_primary_attachment(attachments: list[dict[str, Any]]) -> dict[str, Any] | None:
    """从附件列表中挑选最可能是主招标文件的文档（优先 pdf/doc/docx 且文件名含招标/采购/磋商/比选文件）。"""
    doc_exts = {".pdf", ".doc", ".docx", ".zip"}
    candidates = [a for a in attachments if Path(a.get("fileName") or "").suffix.lower() in doc_exts]
    if not candidates:
        return attachments[0] if attachments else None

    def score(a: dict[str, Any]) -> tuple[int, int, int, float]:
        name = str(a.get("fileName") or "")
        ext = Path(name).suffix.lower()
        is_direct_doc = 1 if ext in {".pdf", ".doc", ".docx"} else 0
        is_tender_name = 1 if any(k in name for k in ("招标文件", "采购文件", "磋商文件", "比选文件", "谈判文件", "发包文件")) else 0
        is_not_junk = 0 if any(k in name for k in ("招标公告", "承诺书", "图纸", "确认函", "清单", "答疑", "操作手册")) else 1
        size = float(a.get("fileSize") or 0)
        return (is_direct_doc, is_tender_name, is_not_junk, size)

    candidates.sort(key=score, reverse=True)
    return candidates[0]


def _decode_zip_filename(zinfo: zipfile.ZipInfo) -> str:
    """兼容 Windows 中文压缩包（未置 UTF-8 标志位 0x800 时还原 CP437 -> GB18030/UTF-8）。"""
    name = zinfo.filename
    if zinfo.flag_bits & 0x800:
        return name
    try:
        raw = name.encode("cp437")
    except UnicodeEncodeError:
        return name
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return name


def maybe_extract_from_zip(zip_path: Path, extract_dir: Path) -> Path | None:
    """若主附件是 zip，尝试解压找出其中的主 pdf/doc/docx（兼容 Windows GBK 中文文件名）。"""
    try:
        with zipfile.ZipFile(zip_path) as zf:
            entries: list[tuple[str, zipfile.ZipInfo]] = []
            for zinfo in zf.infolist():
                if zinfo.is_dir():
                    continue
                dec_name = _decode_zip_filename(zinfo)
                if dec_name.endswith("/") or Path(dec_name).name.startswith((".", "~$")):
                    continue
                if Path(dec_name).suffix.lower() in {".pdf", ".doc", ".docx"}:
                    entries.append((dec_name, zinfo))
            if not entries:
                return None
            entries.sort(
                key=lambda pair: (
                    1 if any(k in pair[0] for k in ("招标文件", "采购文件", "磋商文件", "比选文件", "谈判文件", "发包文件")) else 0,
                    0 if any(k in pair[0] for k in ("招标公告", "承诺书", "确认函", "操作手册")) else 1,
                    pair[1].file_size,
                ),
                reverse=True,
            )
            chosen_dec_name, chosen_info = entries[0]
            extract_dir.mkdir(parents=True, exist_ok=True)
            safe_leaf = re.sub(r'[\\/:*?"<>|\r\n]+', "_", Path(chosen_dec_name).name).strip() or "extracted_tender.pdf"
            out = extract_dir / safe_leaf
            out.write_bytes(zf.read(chosen_info))
            return out
    except Exception:
        return None


def _clean_snippet(s: str, max_len: int = 120) -> str:
    s = re.sub(r"\s+", " ", s).strip()
    return s[:max_len] + ("…" if len(s) > max_len else "")


def find_evidence_snippet(pages: list[dict[str, Any]], pattern: str) -> tuple[int | None, str]:
    """在逐页文本中寻找首个非目录实质命中段落，返回 (页码, 摘录)。"""
    rx = re.compile(pattern)
    fallback: tuple[int | None, str] = (None, "")
    for p in pages:
        pno = p["page"]
        txt = p["text"]
        for m in rx.finditer(txt):
            start = max(0, m.start() - 25)
            end = min(len(txt), m.end() + 75)
            frag = _clean_snippet(txt[start:end])
            # 跳过纯目录页点线
            if "……" in frag or "....." in frag or "PAGEREF" in frag:
                if fallback[0] is None:
                    fallback = (pno, frag)
                continue
            return pno, frag
    return fallback


def detect_procurement_category(title: str, full_text: str) -> str:
    """优先依据项目标题判断采购类型，避免正文“售后服务条款”干扰货物/工程归类。"""
    t = title or ""
    if any(k in t for k in ("维保", "运维", "运营", "物业", "保洁", "安保", "监理", "造价", "咨询", "预结算", "数字化", "检测", "设计", "服务", "代理", "评估")):
        return "服务"
    if any(k in t for k in ("材料采购", "设备", "仪器", "麻醉机", "电刀", "CT", "车辆", "家电", "家具", "货物", "耗材", "软件采购", "硬件采购", "物资")):
        return "货物"
    if any(k in t for k in ("施工", "工程", "改造", "修复", "装修", "总承包", "EPC", "土建", "市政", "道路", "管道")):
        return "工程"
    sample = full_text[:4000]
    if any(k in sample for k in ("施工组织设计", "工程量清单", "施工招标")):
        return "工程"
    if any(k in sample for k in ("货物清单", "交货期", "备品备件", "开箱验收")):
        return "货物"
    if any(k in sample for k in ("服务方案", "驻场", "巡检", "考核办法")):
        return "服务"
    return "综合"


def extract_explicit_total_budget(
    pages: list[dict[str, Any]],
    unit_label: str,
) -> tuple[bool, float | None, str, str]:
    """核验门槛 5（项目总预算下限 ≥ 30 万元，不设上限）。

    保守防误杀原则：
    - 先执行 NFKC 归一化（兼容政府采购 PDF 常见的康熙部首字符，如“预算⾦额”“最⾼限价”）；
    - 仅当正文明确写出「采购预算/项目预算/最高限价/招标控制价」等项目总价，且识别到的最大总价 < 300,000 元时，返回 gate5_ok=False；
    - 未公开具体预算金额（如部分央国企谈判/磋商）、按费率/折扣率（%）或按单价（元/人/月、元/吨等）招标的，一律返回 gate5_ok=True 正常放行。
    """
    rx_unit_after = re.compile(
        r"(?:项目预算|采购预算|采购包预算|预算金额|预算总价|总预算|最高限价|最高投标限价|招标控制价|采购最高限价|控制价(?:总额|总价)?)"
        r"(?:（[^）]{0,16}）|\([^)]{0,16}\))?"
        r"\s*[：:为人民币约合共计总额不超最高]*\s*(?:人民币|RMB|￥|¥)?\s*"
        r"([0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?)\s*(亿元|亿|万元|万|元)"
    )
    rx_unit_in_paren = re.compile(
        r"(?:项目预算|采购预算|采购包预算|预算金额|预算总价|总预算|最高限价|最高投标限价|招标控制价|采购最高限价|控制价(?:总额|总价)?)"
        r"\s*[（(]\s*(?:单位\s*[：:]\s*)?(?:人民币)?\s*(亿元|亿|万元|万|元)\s*[）)]"
        r"\s*[：:为人民币约合共计总额不超最高]*\s*(?:人民币|RMB|￥|¥)?\s*"
        r"([0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?)"
    )
    unit_mult = {"元": 1.0, "万": 10_000.0, "万元": 10_000.0, "亿": 100_000_000.0, "亿元": 100_000_000.0}
    exclude_before = ("保证金", "违约金", "罚款", "工本费", "文件售价", "标书费", "代理费", "服务费", "单价")
    unit_rate_after = re.compile(
        r"^\s*(?:[/／每]\s*(?:人|吨|千克|公斤|台|套|件|项|次|小时|日|天|月|平方|㎡|m2|米|公里|床|车|户|份|单)|%|％)"
    )

    hits: list[tuple[float, int, str]] = []
    for p in pages:
        pno = int(p["page"])
        txt = unicodedata.normalize("NFKC", p["text"] or "")

        for rx, num_grp, unit_grp in ((rx_unit_after, 1, 2), (rx_unit_in_paren, 2, 1)):
            for m in rx.finditer(txt):
                before = txt[max(0, m.start() - 18) : m.start()]
                if any(k in before for k in exclude_before):
                    continue
                after = txt[m.end() : m.end() + 14]
                if unit_rate_after.search(after):
                    continue
                try:
                    num = float(m.group(num_grp).replace(",", ""))
                except ValueError:
                    continue
                yuan = num * unit_mult[m.group(unit_grp)]
                if yuan < 500:
                    continue
                frag = _clean_snippet(txt[max(0, m.start() - 16) : min(len(txt), m.end() + 36)])
                if "……" in frag or "....." in frag or "PAGEREF" in frag:
                    continue
                hits.append((yuan, pno, frag))

    if not hits:
        return True, None, "", ""

    best_yuan, best_pno, best_snip = max(hits, key=lambda x: x[0])
    loc = f"第{best_pno}{unit_label}"
    return (best_yuan >= MIN_TOTAL_BUDGET_YUAN), round(best_yuan, 2), loc, best_snip


def detect_packages(full_text: str, randomness: str, info_id: int) -> dict[str, Any] | None:
    """检测招标文件是否明确包含多个可独立投标标包；若检测到则用 drand 确定性选一包。"""
    head = full_text[:12000]
    found = re.findall(r"(?:第[一二三四五六七八九十\d]+(?:标段|包)|标段[一二三四五六七八九十\d]+|包[1-9]|0[1-9]包)", head)
    unique_pkgs: list[str] = []
    for p in found:
        if p not in unique_pkgs:
            unique_pkgs.append(p)
    if len(unique_pkgs) >= 2:
        ranked = sorted(range(len(unique_pkgs)), key=lambda idx: package_sort_key(randomness, info_id, idx + 1))
        chosen_idx = ranked[0]
        return {
            "detected_packages": unique_pkgs[:8],
            "selected_package": unique_pkgs[chosen_idx],
            "selected_index": chosen_idx + 1,
            "method": "SHA-256(randomness|info_id|pkg|idx)",
        }
    return None


def inspect_tender_document(
    file_path: Path,
    title: str,
    purchasing_unit: str,
    seen_purchasers: set[str],
    seen_title_prefixes: set[str],
    randomness: str,
    info_id: int,
    preview_png: Path | None = None,
) -> dict[str, Any]:
    """对已下载主附件执行 4 条死标准客观检查，返回完整结构化核验结果（临时解压在系统临时目录完成，绝不污染 runs/attachments）。"""
    with contextlib.ExitStack() as stack:
        work_path = file_path
        if file_path.suffix.lower() == ".zip":
            tmp_unzip = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix=f"bidbench_unzip_{info_id}_")))
            extracted = maybe_extract_from_zip(file_path, tmp_unzip)
            if extracted is not None:
                work_path = extracted

        ext = work_path.suffix.lower()
        pages: list[dict[str, Any]] = []
        page_count = 0
        preview_page = 0
        opened_ok = False

        if ext == ".pdf":
            opened_ok, page_count, preview_page, pages = extract_pdf_pages(work_path, preview_png)
        elif ext in {".doc", ".docx"}:
            txt = extract_doc_text(work_path)
            opened_ok = bool(txt.strip())
            if opened_ok:
                # 将 word 文本按约 1500 字切分为逻辑页便于标注位置
                chunk_size = 1500
                for i in range(0, len(txt), chunk_size):
                    pages.append({"page": i // chunk_size + 1, "text": txt[i : i + chunk_size]})
                page_count = len(pages)

        full_text = "\n".join(p["text"] for p in pages)
        char_count = len(full_text)
        cn_chars = len(re.findall(r"[\u4e00-\u9fff]", full_text))

        # --- 门槛 1：真招标文件正文 ---
        only_notice_signals = bool(re.search(r"招标文件(?:请|须)?(?:至|在|从|登录).{0,25}(?:另行|平台|网站)?(?:购买|获取|领取|下载)", full_text[:2500]))
        is_result_notice = bool(re.search(r"中标候选人公示|成交结果公告|废标公告|终止公告|合同公示", title))
        has_chapter_structure = bool(
            re.search(r"(?:第[一二三四五六七八九十\d]+[章篇部分]|投标人须知|供应商须知|采购需求|招标文件|磋商文件|比选文件|采购文件)", full_text)
        )
        gate1_ok = (
            opened_ok
            and not is_result_notice
            and char_count >= 2500
            and has_chapter_structure
            and not (char_count < 6000 and only_notice_signals)
        )

        # --- 门槛 2：明确要求编技术标 ---
        tech_pno, tech_snip = find_evidence_snippet(
            pages,
            r"(?:技术方案|技术标|施工组织设计|施工组织方案|服务方案|实施方案|技术部分|技术响应文件)",
        )
        demand_pno, demand_snip = find_evidence_snippet(
            pages,
            r"(?:采购需求|技术要求|技术参数|技术标准|工程量清单|服务要求|服务内容|建设内容)",
        )
        gate2_ok = bool(tech_snip) and bool(demand_snip)

        # --- 门槛 3：自带可单卷独立评分的技术评分标准（组织者入口直接过滤按相对名次排位赋分的标书） ---
        score_pno, score_snip = find_evidence_snippet(
            pages,
            r"(?:综合评分法|综合评估法|评分标准|评标办法|评分细则|评审标准|分值分配|评分表)",
        )
        points_pno, points_snip = find_evidence_snippet(
            pages,
            r"(?:(?:技术|方案|施工|服务|评审|综合|总分|满分|得分|优得|良得)[^\n。]{0,24}\d+(?:\.\d+)?\s*分|\d+(?:\.\d+)?\s*分[^\n。]{0,16}(?:技术|方案|服务|施工|满分))",
        )
        is_lowest_price_only = bool(re.search(r"最低评标价法|最低价中标", full_text)) and not bool(
            re.search(r"综合评分法|综合评估法", full_text)
        )
        peer_rank_pno, peer_rank_snip = find_evidence_snippet(
            pages,
            r"(?:第\s*[1一]\s*名\s*(?:得|计|赋|给)\s*\d+(?:\.\d+)?\s*分[^\n。]{0,45}第\s*[2二]\s*名\s*(?:得|计|赋|给)\s*\d+|排名第\s*[1一]\s*(?:的)?\s*(?:得|计|赋)\s*\d+(?:\.\d+)?\s*分)",
        )
        has_peer_rank_scoring = bool(peer_rank_snip)
        gate3_ok = bool(score_snip) and bool(points_snip) and not is_lowest_price_only and not has_peer_rank_scoring

        # --- 门槛 4：可读且同日不重复（对 PDF 同时核验跨平台 pypdf 可读，避免抽中 macOS PDFKit 可读但 Linux CI pypdf 乱码的文件） ---
        pypdf_ok = True
        if ext == ".pdf" and opened_ok:
            try:
                from pypdf import PdfReader  # type: ignore

                pr = PdfReader(str(work_path))
                pypdf_txt = "\n".join((pg.extract_text() or "") for pg in pr.pages)
                pypdf_cn = len(re.findall(r"[\u4e00-\u9fff]", pypdf_txt))
                if pypdf_cn < 800:
                    pypdf_ok = False
            except Exception:
                pypdf_ok = False

        readable_ok = opened_ok and cn_chars >= 800 and pypdf_ok
        norm_unit = re.sub(r"\s+", "", purchasing_unit or "")
        norm_prefix = re.sub(r"[（(【\[].*?[）)】\]]", "", title or "")[:14]
        dup_reason = ""
        if not pypdf_ok:
            dup_reason = "PDF 字体映射异常（跨平台 pypdf 提取不足 800 汉字，无法用于公开复算评审）"
        elif norm_unit and norm_unit in seen_purchasers:
            dup_reason = f"与当日已入选项目为同一采购人（{purchasing_unit}）"
        elif len(norm_prefix) >= 8 and norm_prefix in seen_title_prefixes:
            dup_reason = f"与当日已入选项目标题高度重合（{norm_prefix}…）"
        gate4_ok = readable_ok and not dup_reason

        unit_label = "页" if ext == ".pdf" else "逻辑段"

        # --- 门槛 5：项目总预算下限 ≥ 30 万元（不设上限；未公开预算/费率/单价标正常放行） ---
        gate5_ok, detected_budget_yuan, budget_loc, budget_snip = extract_explicit_total_budget(pages, unit_label)

        all_pass = gate1_ok and gate2_ok and gate3_ok and gate4_ok and gate5_ok

        failed_reasons = []
        if not gate1_ok:
            failed_reasons.append("未满足门槛1（非完整正式招标文件正文，或仅公告/另行领取）")
        if not gate2_ok:
            failed_reasons.append("未满足门槛2（未见明确的技术方案/技术标编制及采购需求要求）")
        if not gate3_ok:
            if has_peer_rank_scoring:
                failed_reasons.append(f"未满足门槛3（第{peer_rank_pno}{unit_label}含按相对名次排位赋分条款，组织者入口直接过滤）")
            else:
                failed_reasons.append("未满足门槛3（未见明确的综合评分法技术打分标准）")
        if not gate4_ok:
            failed_reasons.append(f"未满足门槛4（{dup_reason or '文件无法正常解析出可读中文正文'}）")
        if not gate5_ok and detected_budget_yuan is not None:
            failed_reasons.append(
                f"未满足门槛5（{budget_loc}明文总预算/最高限价为 {detected_budget_yuan/10000:.2f} 万元，低于 30 万元实战评测下限）"
            )

        if all_pass:
            loc_score = f"第{score_pno}{unit_label}" if score_pno else "正文"
            loc_pts = f"第{points_pno}{unit_label}" if points_pno else "正文"
            loc_tech = f"第{tech_pno}{unit_label}" if tech_pno else "正文"
            budget_desc = (
                f"{budget_loc}预算/限价约 {detected_budget_yuan/10000:.2f} 万元（≥30万元）"
                if detected_budget_yuan is not None
                else "未设低于30万元的总价上限（未公开总预算或按费率/单价招标，正常放行）"
            )
            reason = (
                f"五项硬门槛全部通过：共 {page_count} {unit_label}（约 {char_count:,} 字）；"
                f"{loc_tech}明确要求编制技术方案/技术标；{loc_score}/{loc_pts}给出明确综合评分标准与分值；{budget_desc}。"
            )
        else:
            reason = "；".join(failed_reasons)

        pkg_info = detect_packages(full_text, randomness, info_id) if all_pass else None
        inspected_name = work_path.name

    return {
        "inspected_file": inspected_name,
        "file_ext": ext,
        "page_count": page_count,
        "unit_label": unit_label,
        "char_count": char_count,
        "cn_char_count": cn_chars,
        "preview_png_exists": bool(preview_png and preview_png.exists()),
        "preview_page": preview_page,
        "category": detect_procurement_category(title, full_text),
        "detected_total_budget_yuan": detected_budget_yuan,
        "gates": {
            "gate1_tender_body": gate1_ok,
            "gate2_tech_requirement": gate2_ok,
            "gate3_scoring_criteria": gate3_ok,
            "gate4_readable_unique": gate4_ok,
            "gate5_budget_floor": gate5_ok,
        },
        "evidence": {
            "tech_location": f"第{tech_pno}{unit_label}" if tech_pno else "",
            "tech_snippet": tech_snip,
            "demand_location": f"第{demand_pno}{unit_label}" if demand_pno else "",
            "demand_snippet": demand_snip,
            "score_location": f"第{score_pno}{unit_label}" if score_pno else "",
            "score_snippet": score_snip,
            "points_location": f"第{points_pno}{unit_label}" if points_pno else "",
            "points_snippet": points_snip,
            "budget_location": budget_loc,
            "budget_snippet": budget_snip,
        },
        "package_assignment": pkg_info,
        "verdict": "入选" if all_pass else "跳过",
        "reason": reason,
    }
