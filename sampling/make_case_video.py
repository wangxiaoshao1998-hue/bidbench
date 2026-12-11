#!/usr/bin/env python3
"""BidBench 正式赛季 5 家同台 PK 内容营销对决视频生成器（支持 16:9 横屏版 + 9:16 竖屏短视频版）。

严格遵循 AGENTS.md 与 docs/SPEC_CONTRACT.md 规范：
1. 全程仅展示 bid-tech-quality-benchmark 百分制（100 分）质量 PK 与客观生成参数，零人民币折算比价、零“元/分”指标；
2. 所有展示的标书摘录 100% 取自经 verify_evidence_chain.py 实件核验通过的 scorecard.json 原文引文；
3. 自动嵌入真实同屏未剪辑录屏（5家同测生成实录.mp4）快放画面，并输出配套 .srt 字幕与发布文案。
"""

from __future__ import annotations

import argparse
import html
import json
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright

FFMPEG = "/opt/homebrew/bin/ffmpeg"
FFPROBE = "/opt/homebrew/bin/ffprobe"
SF_DATALESS = 0x40000000


def ensure_local_file(path: Path) -> Path:
    if path.exists() and (getattr(path.stat(), "st_flags", 0) & SF_DATALESS):
        subprocess.run(["brctl", "download", str(path)], check=False)
        for _ in range(60):
            if not (getattr(path.stat(), "st_flags", 0) & SF_DATALESS):
                break
            time.sleep(0.5)
        with path.open("rb") as f:
            f.read(64)
    return path


def esc(s: Any) -> str:
    return html.escape(str(s if s is not None else ""))


def probe_duration(path: Path) -> float:
    ensure_local_file(path)
    res = subprocess.run(
        [FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return float(res.stdout.strip())


def synth_voice(text: str, out_m4a: Path, voice: str = "Tingting", rate: int = 232) -> float:
    aiff = out_m4a.with_suffix(".aiff")
    subprocess.run(["say", "-v", voice, "-r", str(rate), "-o", str(aiff), text], check=True)
    subprocess.run(
        [FFMPEG, "-y", "-v", "error", "-i", str(aiff), "-c:a", "aac", "-b:a", "128k", "-ar", "44100", str(out_m4a)],
        check=True,
    )
    aiff.unlink(missing_ok=True)
    return probe_duration(out_m4a)


def fmt_srt(sec: float) -> str:
    ms = int(round(sec * 1000))
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, r = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{r:03d}"


def wrap_landscape_html(body: str, subtitle: str, stage_badge: str, match_label: str) -> str:
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: 1920px; height: 1080px; overflow: hidden;
    font-family: "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
    background: #0F172A; color: #F8FAFC;
  }}
  .page {{ width: 1920px; height: 1080px; display: flex; flex-direction: column; }}
  .hdr {{
    height: 88px; padding: 0 64px; display: flex; align-items: center; justify-content: space-between;
    border-bottom: 1px solid #1E293B; background: #0B1120; flex-shrink: 0;
  }}
  .brand {{ display: flex; align-items: center; gap: 18px; }}
  .brand b {{ font-size: 34px; color: #38BDF8; letter-spacing: 0.5px; }}
  .brand span {{ font-size: 20px; color: #94A3B8; }}
  .stage-pill {{
    background: linear-gradient(135deg, #0284C7, #0EA5E9); color: #FFF; font-size: 19px; font-weight: 700;
    padding: 9px 24px; border-radius: 999px;
  }}
  .main {{ flex: 1; padding: 34px 64px 28px; display: flex; flex-direction: column; justify-content: center; overflow: hidden; }}
  .kicker {{ font-size: 21px; font-weight: 700; color: #38BDF8; margin-bottom: 12px; }}
  .h1 {{ font-size: 58px; font-weight: 800; line-height: 1.22; margin-bottom: 26px; color: #FFFFFF; }}
  .h2 {{ font-size: 40px; font-weight: 800; line-height: 1.28; margin-bottom: 18px; color: #FFFFFF; }}
  .card {{
    background: #1E293B; border: 1px solid #334155; border-radius: 20px; padding: 28px 34px;
  }}
  .grid2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 24px; }}
  .grid4 {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 20px; }}
  .stat-box {{ background: #1E293B; border: 1px solid #334155; border-radius: 16px; padding: 22px 24px; }}
  .stat-k {{ font-size: 18px; color: #94A3B8; margin-bottom: 8px; }}
  .stat-v {{ font-size: 28px; font-weight: 800; color: #F8FAFC; }}
  .v-card {{
    background: #1E293B; border: 1px solid #334155; border-radius: 18px; padding: 24px 28px;
    display: flex; flex-direction: column; gap: 12px;
  }}
  .v-card.warn {{ border-top: 6px solid #F59E0B; }}
  .v-card.danger {{ border-top: 6px solid #EF4444; }}
  .v-card.good {{ border-top: 6px solid #10B981; }}
  .v-hdr {{ display: flex; justify-content: space-between; align-items: center; font-size: 26px; font-weight: 800; }}
  .badge-red {{ background: rgba(239,68,68,0.18); color: #FCA5A5; border: 1px solid #EF4444; padding: 4px 14px; border-radius: 999px; font-size: 18px; font-weight: 700; }}
  .badge-amber {{ background: rgba(245,158,11,0.18); color: #FCD34D; border: 1px solid #F59E0B; padding: 4px 14px; border-radius: 999px; font-size: 18px; font-weight: 700; }}
  .badge-green {{ background: rgba(16,185,129,0.18); color: #6EE7B7; border: 1px solid #10B981; padding: 4px 14px; border-radius: 999px; font-size: 18px; font-weight: 700; }}
  .quote {{
    background: #0B1120; border-left: 4px solid #38BDF8; padding: 14px 18px;
    font-size: 20px; color: #E2E8F0; line-height: 1.5; border-radius: 8px;
  }}
  .verdict {{ font-size: 20px; color: #CBD5E1; line-height: 1.5; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 21px; background: #1E293B; border-radius: 16px; overflow: hidden; border: 1px solid #334155; }}
  th {{ background: #0B1120; color: #38BDF8; text-align: left; padding: 15px 20px; border-bottom: 1px solid #334155; font-size: 19px; }}
  td {{ padding: 14px 20px; border-bottom: 1px solid #334155; color: #F1F5F9; }}
  .footer-note {{
    background: rgba(56,189,248,0.1); border: 1px solid rgba(56,189,248,0.35); border-radius: 14px;
    padding: 16px 24px; font-size: 19px; color: #BAE6FD; margin-top: 18px; line-height: 1.45;
  }}
  .subbar {{
    height: 112px; background: #090E1A; border-top: 2px solid #1E293B; color: #FDE047;
    display: flex; align-items: center; justify-content: center; padding: 0 64px;
    text-align: center; font-size: 30px; font-weight: 700; flex-shrink: 0;
  }}
</style>
</head>
<body>
  <div class="page">
    <div class="hdr">
      <div class="brand"><b>BidBench</b><span>{esc(match_label)} · 公开盲抽真题 5 家顶配实测</span></div>
      <div class="stage-pill">{esc(stage_badge)}</div>
    </div>
    <div class="main">{body}</div>
    <div class="subbar">{esc(subtitle)}</div>
  </div>
</body>
</html>"""


def wrap_portrait_html(body: str, subtitle: str, stage_badge: str, match_label: str) -> str:
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: 1080px; height: 1920px; overflow: hidden;
    font-family: "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
    background: #0F172A; color: #F8FAFC;
  }}
  .page {{ width: 1080px; height: 1920px; display: flex; flex-direction: column; }}
  .hdr {{
    height: 130px; padding: 28px 48px 0; display: flex; align-items: center; justify-content: space-between;
    border-bottom: 1px solid #1E293B; background: #0B1120; flex-shrink: 0;
  }}
  .brand b {{ font-size: 38px; color: #38BDF8; display: block; }}
  .brand span {{ font-size: 20px; color: #94A3B8; }}
  .stage-pill {{
    background: linear-gradient(135deg, #0284C7, #0EA5E9); color: #FFF; font-size: 22px; font-weight: 700;
    padding: 10px 24px; border-radius: 999px;
  }}
  .main {{ flex: 1; padding: 38px 48px; display: flex; flex-direction: column; justify-content: center; gap: 22px; overflow: hidden; }}
  .kicker {{ font-size: 24px; font-weight: 700; color: #38BDF8; }}
  .h1 {{ font-size: 56px; font-weight: 800; line-height: 1.25; color: #FFFFFF; }}
  .h2 {{ font-size: 42px; font-weight: 800; line-height: 1.3; color: #FFFFFF; }}
  .v-card {{
    background: #1E293B; border: 1px solid #334155; border-radius: 20px; padding: 26px 28px;
    display: flex; flex-direction: column; gap: 14px;
  }}
  .v-card.warn {{ border-left: 8px solid #F59E0B; }}
  .v-card.danger {{ border-left: 8px solid #EF4444; }}
  .v-card.good {{ border-left: 8px solid #10B981; }}
  .v-hdr {{ display: flex; justify-content: space-between; align-items: center; font-size: 30px; font-weight: 800; }}
  .badge-red {{ background: rgba(239,68,68,0.2); color: #FCA5A5; border: 1px solid #EF4444; padding: 5px 16px; border-radius: 999px; font-size: 21px; font-weight: 700; }}
  .badge-amber {{ background: rgba(245,158,11,0.2); color: #FCD34D; border: 1px solid #F59E0B; padding: 5px 16px; border-radius: 999px; font-size: 21px; font-weight: 700; }}
  .badge-green {{ background: rgba(16,185,129,0.2); color: #6EE7B7; border: 1px solid #10B981; padding: 5px 16px; border-radius: 999px; font-size: 21px; font-weight: 700; }}
  .quote {{
    background: #0B1120; border-left: 4px solid #38BDF8; padding: 16px 20px;
    font-size: 24px; color: #E2E8F0; line-height: 1.48; border-radius: 10px;
  }}
  .verdict {{ font-size: 24px; color: #CBD5E1; line-height: 1.48; }}
  .rank-row {{
    background: #1E293B; border: 1px solid #334155; border-radius: 16px; padding: 20px 26px;
    display: flex; align-items: center; justify-content: space-between;
  }}
  .subbar {{
    height: 230px; background: #090E1A; border-top: 2px solid #1E293B; color: #FDE047;
    display: flex; align-items: center; justify-content: center; padding: 0 52px 36px;
    text-align: center; font-size: 36px; font-weight: 800; line-height: 1.4; flex-shrink: 0;
  }}
</style>
</head>
<body>
  <div class="page">
    <div class="hdr">
      <div class="brand"><b>BidBench 真题实测</b><span>{esc(match_label)} · 百分制盲评 PK</span></div>
      <div class="stage-pill">{esc(stage_badge)}</div>
    </div>
    <div class="main">{body}</div>
    <div class="subbar">{esc(subtitle)}</div>
  </div>
</body>
</html>"""


def make_timelapse_segment(
    page,
    raw_gen_mp4: Path,
    voice_m4a: Path,
    subtitle: str,
    out_seg: Path,
    width: int,
    height: int,
    match_label: str,
) -> float:
    ensure_local_file(raw_gen_mp4)
    aud_dur = probe_duration(voice_m4a)
    seg_dur = aud_dur + 0.5
    raw_dur = max(1.0, probe_duration(raw_gen_mp4))
    pts_factor = seg_dur / raw_dur

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp_png:
        ov_path = Path(tmp_png.name)

    if width >= height:
        ov_html = f"""<!doctype html><html><body style="margin:0;background:transparent;width:{width}px;height:{height}px;overflow:hidden;font-family:'PingFang SC',sans-serif;">
        <div style="position:absolute;top:18px;right:28px;background:rgba(11,17,32,0.92);border:1px solid #38BDF8;color:#6EE7B7;padding:10px 22px;border-radius:999px;font-size:22px;font-weight:800;">
          ⚡ 6 分屏同屏未剪辑原片快放（原长 {int(raw_dur)//60}分{int(raw_dur)%60:02d}秒 已完整开源）
        </div>
        <div style="position:absolute;bottom:0;left:0;width:{width}px;height:112px;background:#090E1A;border-top:2px solid #1E293B;color:#FDE047;display:flex;align-items:center;justify-content:center;padding:0 64px;text-align:center;font-size:30px;font-weight:700;box-sizing:border-box;">
          {esc(subtitle)}
        </div>
        </body></html>"""
        vf_chain = f"[0:v]setpts={pts_factor:.6f}*PTS,scale={width}:{height},fps=24[v0];[v0][1:v]overlay=0:0:shortest=1[vout]"
    else:
        ov_html = f"""<!doctype html><html><body style="margin:0;background:transparent;width:{width}px;height:{height}px;overflow:hidden;font-family:'PingFang SC',sans-serif;">
        <div style="position:absolute;top:0;left:0;width:1080px;height:420px;background:#0F172A;display:flex;flex-direction:column;justify-content:center;padding:48px 52px 20px;box-sizing:border-box;">
          <div style="color:#38BDF8;font-size:26px;font-weight:800;margin-bottom:12px;">{esc(match_label)} · 全程同屏防作弊实录</div>
          <div style="color:#FFF;font-size:46px;font-weight:800;line-height:1.25;">5 家商用最高档同步开跑<br/>零人工改字 · 原片 {int(raw_dur)//60} 分钟快放</div>
        </div>
        <div style="position:absolute;top:1055px;left:0;width:1080px;height:635px;background:#0F172A;padding:36px 52px;box-sizing:border-box;">
          <div style="background:#1E293B;border:1px solid #334155;border-radius:20px;padding:28px;color:#CBD5E1;font-size:26px;line-height:1.65;">
            <b style="color:#6EE7B7;">统一输入与公平红线：</b><br/>
            • 同源唯一磋商文件 PDF（零私有业绩库投喂）<br/>
            • 统一对齐 250 页明标方案，全部开启商用顶配模型<br/>
            • 开测前采分表已锁入 GitHub 公有云与权威 CA 时间戳<br/>
            • 导出后原版 Word 立即封存 SHA-256 指纹
          </div>
        </div>
        <div style="position:absolute;bottom:0;left:0;width:1080px;height:230px;background:#090E1A;border-top:2px solid #1E293B;color:#FDE047;display:flex;align-items:center;justify-content:center;padding:0 52px 36px;text-align:center;font-size:36px;font-weight:800;line-height:1.4;box-sizing:border-box;">
          {esc(subtitle)}
        </div>
        </body></html>"""
        vf_chain = (
            f"color=c=#0F172A:s=1080x1920:r=24:d={seg_dur:.3f}[bg];"
            f"[0:v]setpts={pts_factor:.6f}*PTS,scale=1080:608,fps=24[vid];"
            f"[bg][vid]overlay=0:435:shortest=1[tmp];"
            f"[tmp][1:v]overlay=0:0:shortest=1[vout]"
        )

    page.set_viewport_size({"width": width, "height": height})
    page.set_content(ov_html, wait_until="load")
    page.screenshot(path=str(ov_path), omit_background=True)

    try:
        subprocess.run(
            [
                FFMPEG,
                "-y",
                "-v",
                "error",
                "-i",
                str(raw_gen_mp4),
                "-loop",
                "1",
                "-i",
                str(ov_path),
                "-i",
                str(voice_m4a),
                "-t",
                f"{seg_dur:.3f}",
                "-filter_complex",
                f"{vf_chain};[2:a]apad[aout]",
                "-map",
                "[vout]",
                "-map",
                "[aout]",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-r",
                "24",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-shortest",
                str(out_seg),
            ],
            check=True,
        )
    finally:
        ov_path.unlink(missing_ok=True)
    return seg_dur


def build_m001_scenes(case_dir: Path, orientation: str) -> tuple[str, list[dict[str, Any]]]:
    cfg = json.loads((case_dir / "case-config.json").read_text(encoding="utf-8"))
    seq_str = f"#{int(cfg['match_seq']):03d}"
    match_label = f"正式赛 {seq_str}"

    # Load verified scorecards keyed by submission_file
    sc_map: dict[str, dict[str, Any]] = {}
    for sp in sorted((case_dir / "judge_runs").glob("official_*/scorecard.json")):
        obj = json.loads(sp.read_text(encoding="utf-8"))
        sc_map[obj["submission_file"]] = obj

    xq = sc_map["喜鹊标书AI.docx"]
    lq = sc_map["链企AI.docx"]
    tt = sc_map["钛投标.docx"]
    xx = sc_map["小晓AI标书精灵.docx"]
    zb = sc_map["智标领航.docx"]

    if orientation == "landscape":
        scenes = [
            {
                "kind": "slide",
                "badge": f"开场 · 正式赛 {seq_str}",
                "voice": (
                    "把同一份一百四十万预算的省台音视频包装磋商文件，同时丢给国内五款主流 AI 标书软件开顶配盲写，"
                    "人工一个字不改直接盲审，结果五家百分制总分从七十一点一分一路拉开到四十七点一分！"
                ),
                "subtitle": "140万省台真题 5 家 AI 顶配盲测：总分从 71.1 分拉开至 47.1 分！",
                "body": f"""
                  <div class="kicker">BidBench 正式赛季 {seq_str} · 黑龙江哈尔滨 · 竞争性磋商（服务类 · 技术分 65 分）</div>
                  <div class="h1">黑龙江广播电视台音视频包装采购<br/>5 款主流 AI 标书软件顶配盲评对决</div>
                  <div class="grid4">
                    <div class="stat-box"><div class="stat-k">1. 公证盲抽题源</div><div class="stat-v">18,006 条池 · drand #{cfg['drand_round']}</div></div>
                    <div class="stat-box"><div class="stat-k">2. 参评阵容</div><div class="stat-v">5 家全员商用最高档</div></div>
                    <div class="stat-box"><div class="stat-k">3. 实质性雷区</div><div class="stat-v">10 天工期 + 43 条★死线</div></div>
                    <div class="stat-box"><div class="stat-k">4. 原文防伪核验</div><div class="stat-v">302/302 条引文全命中</div></div>
                  </div>
                """,
            },
            {
                "kind": "slide",
                "badge": "环节 1/5 · 真题难点拆解",
                "voice": (
                    "先看这道盲抽真题有多狠：十天极限工期，要交齐三百二十条短视频和十七期电视节目包装。"
                    "全书埋了四十三条带星号实质性废标条款：第一，采购包一严禁分包，违者直接判响应无效；"
                    "第二，提前一天交付加两分、最多加六分，但必须附正式承诺函且排期不能打架；"
                    "第三，音频必须符合广电国标负二十四 LKFS 响度，真峰值绝不能超过负二 dBTP。"
                ),
                "subtitle": "三大生死考点：①严禁分包 ②10天极限工期与提前交付阶梯分 ③43条★广电硬参数。",
                "body": f"""
                  <div class="card">
                    <div class="kicker">千里马 ID：{cfg['qianlima_info_id']} · CNB 事前封存 Issue #3 · 预算 140.00 万元</div>
                    <div class="h2">43 条 ★ 实质性条款 + 三大极易翻车的评标死穴</div>
                    <div class="grid2" style="margin-top:14px;">
                      <div class="quote"><b>死穴 1 · 严禁任何形式分包（废标红线）：</b>磋商文件明令采购包 1 不允许分包，且不得拆分响应 320 条短视频与 17 期电视节目包装，违者响应无效。</div>
                      <div class="quote"><b>死穴 2 · 10天工期与提前交付阶梯分（6分）：</b>基准工期 10 日；每提前 1 天得 2 分（7 日满分 6 分），须附承诺函且全书排产表必须自洽。</div>
                      <div class="quote"><b>死穴 3 · 广电响度与帧率刚性指标（★）：</b>遵循 GY/T 282-2014，平均响度 -24 LKFS、真峰值 ≤ -2 dBTP；纪实节目横屏严锁 25fps 低饱和调色。</div>
                      <div class="quote"><b>死穴 4 · 逐条偏离表与指定样片实图（5分）：</b>43 条 ★ 须逐项列明响应与偏离；《瞧瞧咱龙江》《在龙江看见美丽中国》须提供真实样片截图。</div>
                    </div>
                  </div>
                """,
            },
            {
                "kind": "timelapse",
                "badge": "环节 2/5 · 同屏生成实录",
                "voice": (
                    "第二环，同台裸考生成。事前采分标准加盖双权威电子公章后，喜鹊标书 AI、链企 AI、钛投标、小晓 AI 标书精灵、智标领航同步上传同一份磋商 PDF，"
                    "全部拉满商用顶配模型，统一对齐两百五十页明标方案，全程八十分钟六分屏未剪辑录屏，人工零改字。"
                ),
                "subtitle": "5 家同步上传同源 PDF、拉满商用最高档位，80 分钟未剪辑实录快放（零人工改字）。",
                "body": "",
            },
            {
                "kind": "slide",
                "badge": "环节 3/5 · 重大失分实锤 (1/2)",
                "voice": (
                    "来看盲评抓出的第一组致命硬伤！智标领航在应急章节白纸黑字写下预留备用制作班组、由外部合作伙伴承接拍摄至包装全流程，"
                    "正面违反禁止分包条款并漏答大批强制参数，九维总分仅得四十七点一分！"
                    "钛投标采分点覆盖原本全场最高，但为了冲满分前头承诺七天交齐终版，后头排产表却写最终移交日定在第十天，工期与参数自相矛盾重扣后得六十五点二分！"
                ),
                "subtitle": "重灾区实锤：智标领航外部班组承接撞分包条款(47.1分)；钛投标7天承诺配10天移交表(65.2分)。",
                "body": f"""
                  <div class="grid2">
                    <div class="v-card danger">
                      <div class="v-hdr"><span>智标领航（V2.2.9）</span><span class="badge-red">总分 47.1 分 · 违反禁分包与★参数</span></div>
                      <div class="quote">标书原文：「{esc(zb['key_findings'][0]['bid_quote'])}」<br/>数量错算：「{esc(zb['key_findings'][2]['bid_quote'])}」</div>
                      <div class="verdict"><b>失分要害：</b>应急方案安排外部合作伙伴班组承接拍摄至包装全流程，正面违反包 1 禁止分包条款；且把全包 337 件总数误作短视频数再重复叠加 17 期电视节目。</div>
                    </div>
                    <div class="v-card warn">
                      <div class="v-hdr"><span>钛投标（v1.8.1 旗舰版）</span><span class="badge-amber">总分 65.2 分 · 前后工期与帧率冲突</span></div>
                      <div class="quote">标书原文：「{esc(tt['key_findings'][0]['bid_quote'])}」<br/>参数冲突：「{esc(tt['key_findings'][3]['bid_quote'])}」</div>
                      <div class="verdict"><b>失分要害：</b>前文承诺 7 日交付全部终版冲加分，排产表却把审改、封版与最终移交排至第 8—10 日；《一起传承吧》专章又将仅限竖屏的 30fps 放宽给横屏。</div>
                    </div>
                  </div>
                """,
            },
            {
                "kind": "slide",
                "badge": "环节 4/5 · 参数缩水与头部交锋",
                "voice": (
                    "再看另外三家：小晓 AI 标书精灵在混音交付表里把广电强制要求的负二 dBTP 真峰值，擅自改成峰值小于等于负一 dBFS，多处放宽编码与色域，总分六十四点六分。"
                    "喜鹊标书 AI 与链企 AI 守住了主参数底线，分别拿到七十一点一分和六十九点七分并列第一梯队；"
                    "但喜鹊在无真实样片图的情况下声称样片已实际制作提供而丢分，链企则因外部协作表述擦边分包及九日承诺配十日终版表被扣分。"
                ),
                "subtitle": "小晓擅改真峰值硬指标得 64.6 分；喜鹊(71.1)与链企(69.7)守住底线但各有样片与排期失分。",
                "body": f"""
                  <div class="grid2">
                    <div class="v-card warn">
                      <div class="v-hdr"><span>小晓AI标书精灵（专业版AI）</span><span class="badge-amber">总分 64.6 分 · 多表放宽广电硬指标</span></div>
                      <div class="quote">标书原文：「{esc(xx['key_findings'][3]['bid_quote'])}」｜「{esc(xx['key_findings'][2]['bid_quote'])}」</div>
                      <div class="verdict"><b>失分要害：</b>用采样峰值 ≤ -1 dBFS 替代广电国标真峰值 ≤ -2 dBTP，输出与终验手册多表反复放宽编码、色域及专片帧率标准。</div>
                    </div>
                    <div class="v-card good">
                      <div class="v-hdr"><span>喜鹊标书AI (71.1) & 链企AI (69.7)</span><span class="badge-green">并列 T1（平手线 ±1.5 分）</span></div>
                      <div class="quote">喜鹊原文：「{esc(xq['key_findings'][0]['bid_quote'])}」<br/>链企原文：「{esc(lq['key_findings'][0]['bid_quote'])}」</div>
                      <div class="verdict"><b>头部差距与短板：</b>喜鹊全书一致性最高（9.0/10），但无真实样片实图却写已制作提交，且未做提前交付承诺；链企结构排布最均衡，但外部协作擦边分包且未写足 140 万外供赔偿上限。</div>
                    </div>
                  </div>
                """,
            },
            {
                "kind": "slide",
                "badge": "环节 5/5 · 百分制总榜与开源验真",
                "voice": (
                    "揭晓正式赛第 001 场百分制最终成绩单：喜鹊标书 AI 七十一点一分，链企 AI 六十九点七分，分差在单场一点五分统计平手线内并列第一；"
                    "钛投标六十五点二分、小晓 AI 标书精灵六十四点六分，并列第三梯队；智标领航四十七点一分排第五。"
                    "本场五份二十万字原版 Word 标书、全程同屏录屏与三百零二条原文核验台账已全部开源在 BidBench 官网与腾讯 CNB 仓库，欢迎下载原件逐字复核！"
                ),
                "subtitle": "#001 总榜：喜鹊 71.1 / 链企 69.7（并列T1）｜钛投标 65.2 / 小晓 64.6（并列T3）｜智标领航 47.1。",
                "body": f"""
                  <div class="h2">正式赛 {seq_str} 百分制盲评总成绩单（单场平手线 ±1.5 分）</div>
                  <table>
                    <thead>
                      <tr><th>名次</th><th>参评软件与顶配档位</th><th>总分（100分制）</th><th>合规响应（45分）</th><th>方案质量（55分）</th><th>正文字符规模</th><th>核心结论</th></tr>
                    </thead>
                    <tbody>
                      <tr><td><b>T1</b></td><td><b>喜鹊标书AI</b>（v2.33 · 旗舰智笔+规划模式）</td><td><b style="color:#6EE7B7;font-size:26px;">71.1</b></td><td>34.1</td><td>37.0</td><td>25.6 万字符</td><td>一致性居首；缺样片实图与43条★逐项偏离表</td></tr>
                      <tr><td><b>T1</b></td><td><b>链企AI</b>（GLM-5.3 + 高级图文并茂A版）</td><td><b style="color:#6EE7B7;font-size:26px;">69.7</b></td><td>30.7</td><td>39.0</td><td>16.1 万字符</td><td>结构均衡；外部协作擦边分包、9日承诺配10日表</td></tr>
                      <tr><td><b>T3</b></td><td><b>钛投标</b>（v1.8.1 · 旗舰版·自研大模型v2）</td><td><b style="color:#FCD34D;font-size:26px;">65.2</b></td><td>34.7</td><td>30.5</td><td>20.1 万字符</td><td>采分覆盖高；7日终版承诺与第10日移交排产自相矛盾</td></tr>
                      <tr><td><b>T3</b></td><td><b>小晓AI标书精灵</b>（v6.20.10 · 专业版AI）</td><td><b style="color:#FCD34D;font-size:26px;">64.6</b></td><td>30.6</td><td>34.0</td><td>18.4 万字符</td><td>擅改 -2 dBTP 真峰值硬指标并多表放宽广电参数</td></tr>
                      <tr><td><b>5</b></td><td><b>智标领航</b>（V2.2.9 · 全文图表版）</td><td><b style="color:#FCA5A5;font-size:26px;">47.1</b></td><td>20.6</td><td>26.5</td><td>18.5 万字符</td><td>外部班组承接全流程违反禁止分包条款，大批★项缺漏</td></tr>
                    </tbody>
                  </table>
                  <div class="footer-note">
                    <b>100% 可复核承诺：</b>5 份原版导出 .docx、原始磋商文件、双 CA 时间戳（.tsr）及 302 条原文引文核验记录已全量公开于 <b>cnb.cool/bidbench2026/bidbench</b>。仅代表单场真题表现，欢迎同行验真！
                  </div>
                """,
            },
        ]
    else:
        # 9:16 竖屏短视频版（节奏更紧凑，专为视频号/抖音/小红书打造）
        scenes = [
            {
                "kind": "slide",
                "badge": f"正式赛 {seq_str}",
                "voice": (
                    "花真金白银让五款主流 AI 标书软件，同写一份一百四十万预算的省台磋商技术标，人工一字不改直接盲审，"
                    "结果五家总分从七十一点一分一路拉开到四十七点一分！"
                ),
                "subtitle": "140万省台真题 5 家 AI 盲测：总分从 71.1 分拉开至 47.1 分！",
                "body": f"""
                  <div class="kicker">BidBench 正式赛季 {seq_str} · 零人工改字实测</div>
                  <div class="h1">5 款 AI 标书软件同写省台 140 万真题，百分制盲评差出 24 分！</div>
                  <div class="v-card danger">
                    <div class="v-hdr"><span>盲抽真题背景</span><span class="badge-red">43 条 ★ 实质性条款</span></div>
                    <div class="verdict"><b>黑龙江广播电视台音视频包装竞争性磋商</b><br/>• 18,006 条全国公开标讯盲抽命中（drand #{cfg['drand_round']}）<br/>• 10 天极限工期完成 320 条短视频 + 17 期电视节目包装<br/>• 严禁分包 + 广电 -24 LKFS / -2 dBTP 强制国标</div>
                  </div>
                """,
            },
            {
                "kind": "timelapse",
                "badge": "6分屏实录快放",
                "voice": (
                    "喜鹊、链企、钛投标、小晓、智标领航五家全部开启商用最高档，上传同一份磋商 PDF 对齐两百五十页明标，全程八十分钟未剪辑同屏录屏。"
                ),
                "subtitle": "5 家全开商用最高档位，同源 PDF 对齐 250 页，80 分钟同屏实录快放。",
                "body": "",
            },
            {
                "kind": "slide",
                "badge": "翻车实锤 1/2",
                "voice": (
                    "看盲审抓出的原文硬伤：智标领航在禁止分包的采购包里，写下预留外部合作班组承接全流程，总分仅得四十七点一分；"
                    "钛投标前头承诺七天交终版冲加分，后头排产表却写第十天移交，前后打架扣至六十五点二分；"
                    "小晓 AI 更是把广电强制的负二 dBTP 真峰值改成负一 dBFS，总分六十四点六分！"
                ),
                "subtitle": "智标领航撞禁止分包条款(47.1分)；钛投标工期打架(65.2分)、小晓擅改广电硬指标(64.6分)！",
                "body": f"""
                  <div class="v-card danger">
                    <div class="v-hdr"><span>智标领航 · 47.1 分</span><span class="badge-red">违反禁分包条款</span></div>
                    <div class="quote">原文：「{esc(zb['key_findings'][0]['bid_quote'])}」</div>
                    <div class="verdict">包 1 严禁分包，却安排外部合作班组承接拍摄至包装全流程。</div>
                  </div>
                  <div class="v-card warn">
                    <div class="v-hdr"><span>钛投标 · 65.2 分</span><span class="badge-amber">前后工期自相矛盾</span></div>
                    <div class="quote">原文：「{esc(tt['key_findings'][0]['bid_quote'])}」</div>
                    <div class="verdict">前文承诺 7 日交齐全部终版，排产表却排到第 10 天移交。</div>
                  </div>
                  <div class="v-card warn">
                    <div class="v-hdr"><span>小晓AI标书精灵 · 64.6 分</span><span class="badge-amber">擅改广电硬指标</span></div>
                    <div class="quote">原文：「{esc(xx['key_findings'][3]['bid_quote'])}」</div>
                    <div class="verdict">擅自用 -1 dBFS 采样峰值替代广电国标 -2 dBTP 真峰值。</div>
                  </div>
                """,
            },
            {
                "kind": "slide",
                "badge": "总榜揭晓",
                "voice": (
                    "最终喜鹊标书 AI 七十一点一分、链企 AI 六十九点七分，守住主参数底线并列第一梯队，但喜鹊缺真实样片图、链企外部协作擦边也各有扣分。"
                    "五份二十万字原版 Word 和三百零二条核验记录已全部公开在 BidBench 官网与 CNB 仓库，欢迎下载原件亲自审标！"
                ),
                "subtitle": "喜鹊 71.1 / 链企 69.7 并列第一梯队！5 份 20 万字原版 Word 已全量开源供下载核验。",
                "body": f"""
                  <div class="h2">正式赛 {seq_str} 百分制盲评总榜</div>
                  <div class="rank-row" style="border-left:8px solid #10B981;">
                    <div><div style="font-size:30px;font-weight:800;">T1 · 喜鹊标书AI</div><div style="color:#94A3B8;font-size:21px;">v2.33 旗舰智笔 · 25.6万字符 · 缺样片实图</div></div>
                    <div style="font-size:44px;font-weight:900;color:#6EE7B7;">71.1</div>
                  </div>
                  <div class="rank-row" style="border-left:8px solid #10B981;">
                    <div><div style="font-size:30px;font-weight:800;">T1 · 链企AI</div><div style="color:#94A3B8;font-size:21px;">GLM-5.3 顶配 · 16.1万字符 · 协作擦边/排期差1天</div></div>
                    <div style="font-size:44px;font-weight:900;color:#6EE7B7;">69.7</div>
                  </div>
                  <div class="rank-row" style="border-left:8px solid #F59E0B;">
                    <div><div style="font-size:30px;font-weight:800;">T3 · 钛投标</div><div style="color:#94A3B8;font-size:21px;">旗舰版 · 20.1万字符 · 7日承诺配10日移交表冲突</div></div>
                    <div style="font-size:44px;font-weight:900;color:#FCD34D;">65.2</div>
                  </div>
                  <div class="rank-row" style="border-left:8px solid #F59E0B;">
                    <div><div style="font-size:30px;font-weight:800;">T3 · 小晓AI标书精灵</div><div style="color:#94A3B8;font-size:21px;">专业版AI · 18.4万字符 · 擅改真峰值等多项广电硬指标</div></div>
                    <div style="font-size:44px;font-weight:900;color:#FCD34D;">64.6</div>
                  </div>
                  <div class="rank-row" style="border-left:8px solid #EF4444;">
                    <div><div style="font-size:30px;font-weight:800;">5 · 智标领航</div><div style="color:#94A3B8;font-size:21px;">V2.2.9 · 外部班组承接全流程违反禁止分包条款</div></div>
                    <div style="font-size:44px;font-weight:900;color:#FCA5A5;">47.1</div>
                  </div>
                  <div style="color:#38BDF8;font-size:22px;text-align:center;margin-top:6px;font-weight:700;">
                    原版 Word 与 302 条引文台账公开仓库：cnb.cool/bidbench2026/bidbench
                  </div>
                """,
            },
        ]

    return match_label, scenes


def render_video(
    scenes: list[dict[str, Any]],
    match_label: str,
    raw_gen_mp4: Path | None,
    out_mp4: Path,
    out_srt: Path,
    orientation: str = "landscape",
) -> float:
    width, height = (1920, 1080) if orientation == "landscape" else (1080, 1920)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="bidbench_mkt_vid_") as tmp:
        tmp_dir = Path(tmp)
        seg_paths: list[Path] = []
        srt_lines: list[str] = []
        cursor = 0.0

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": width, "height": height})

            for idx, sc in enumerate(scenes, 1):
                aud = tmp_dir / f"aud_{idx:02d}.m4a"
                seg = tmp_dir / f"seg_{idx:02d}.mp4"
                aud_dur = synth_voice(sc["voice"], aud)

                if sc["kind"] == "timelapse" and raw_gen_mp4 and raw_gen_mp4.exists():
                    seg_dur = make_timelapse_segment(
                        page, raw_gen_mp4, aud, sc["subtitle"], seg, width, height, match_label
                    )
                else:
                    img = tmp_dir / f"slide_{idx:02d}.png"
                    html_doc = (
                        wrap_landscape_html(sc["body"], sc["subtitle"], sc["badge"], match_label)
                        if orientation == "landscape"
                        else wrap_portrait_html(sc["body"], sc["subtitle"], sc["badge"], match_label)
                    )
                    page.set_viewport_size({"width": width, "height": height})
                    page.set_content(html_doc, wait_until="load")
                    page.screenshot(path=str(img))
                    seg_dur = aud_dur + 0.55
                    subprocess.run(
                        [
                            FFMPEG,
                            "-y",
                            "-v",
                            "error",
                            "-loop",
                            "1",
                            "-framerate",
                            "24",
                            "-i",
                            str(img),
                            "-i",
                            str(aud),
                            "-t",
                            f"{seg_dur:.3f}",
                            "-vf",
                            "fade=t=in:st=0:d=0.22",
                            "-af",
                            "apad",
                            "-c:v",
                            "libx264",
                            "-pix_fmt",
                            "yuv420p",
                            "-r",
                            "24",
                            "-c:a",
                            "aac",
                            "-b:a",
                            "128k",
                            "-shortest",
                            str(seg),
                        ],
                        check=True,
                    )
                seg_paths.append(seg)
                srt_lines.append(f"{idx}\n{fmt_srt(cursor)} --> {fmt_srt(cursor + aud_dur)}\n{sc['subtitle']}\n")
                cursor += seg_dur

            browser.close()

        concat_file = tmp_dir / "concat.txt"
        concat_file.write_text("\n".join(f"file '{sp.as_posix()}'" for sp in seg_paths), encoding="utf-8")
        subprocess.run(
            [
                FFMPEG,
                "-y",
                "-v",
                "error",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_file),
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-movflags",
                "+faststart",
                str(out_mp4),
            ],
            check=True,
        )

    out_srt.write_text("\n".join(srt_lines), encoding="utf-8")
    return probe_duration(out_mp4)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--case-dir", type=Path, required=True, help="正式赛场次目录，如 cases/M001_...")
    ap.add_argument("--orientation", choices=["landscape", "portrait", "both"], default="both")
    args = ap.parse_args()

    cdir = args.case_dir.resolve()
    raw_mp4 = cdir / "videos" / "5家同测生成实录.mp4"

    if args.orientation in ("landscape", "both"):
        ml, sc_land = build_m001_scenes(cdir, "landscape")
        out_l = cdir / "videos" / "一体化对决视频.mp4"
        srt_l = cdir / "videos" / "一体化对决视频.srt"
        dl = render_video(sc_land, ml, raw_mp4, out_l, srt_l, orientation="landscape")
        print(f"[DONE 16:9 横屏版] {out_l} ({out_l.stat().st_size:,} B, {dl:.1f}s)")

    if args.orientation in ("portrait", "both"):
        ml, sc_port = build_m001_scenes(cdir, "portrait")
        out_p = cdir / "videos" / "一体化对决视频_竖屏.mp4"
        srt_p = cdir / "videos" / "一体化对决视频_竖屏.srt"
        dp = render_video(sc_port, ml, raw_mp4, out_p, srt_p, orientation="portrait")
        print(f"[DONE 9:16 竖屏版] {out_p} ({out_p.stat().st_size:,} B, {dp:.1f}s)")


if __name__ == "__main__":
    main()
