#!/usr/bin/env python3
"""BidBench 每日抽题《总结录像.mp4》自动生成器（配中文旁白与 .srt 字幕）。

支持两种用法：
1. 基于真实抽题复核包自动生成：
   /opt/homebrew/bin/python3 make_summary_video.py --run-dir ../runs/2026-11-30
2. 基于任意演示/自定义 JSON 生成（不一定使用实录数据）：
   /opt/homebrew/bin/python3 make_summary_video.py --demo --out-dir ../runs/demo_summary
"""

from __future__ import annotations

import argparse
import html
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright

FFMPEG = "/opt/homebrew/bin/ffmpeg"
FFPROBE = "/opt/homebrew/bin/ffprobe"


def esc(s: Any) -> str:
    return html.escape(str(s or ""))


def probe_duration(media_path: Path) -> float:
    res = subprocess.run(
        [
            FFPROBE,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(media_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return float(res.stdout.strip())


def synth_voice(text: str, out_m4a: Path, voice: str = "Tingting", rate: int = 235) -> float:
    aiff = out_m4a.with_suffix(".aiff")
    subprocess.run(["say", "-v", voice, "-r", str(rate), "-o", str(aiff), text], check=True)
    subprocess.run(
        [FFMPEG, "-y", "-v", "error", "-i", str(aiff), "-c:a", "aac", "-b:a", "128k", "-ar", "44100", str(out_m4a)],
        check=True,
    )
    aiff.unlink(missing_ok=True)
    return probe_duration(out_m4a)


def fmt_srt_ts(seconds: float) -> str:
    ms = int(round(seconds * 1000))
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, ms_rem = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms_rem:03d}"


def wrap_slide_html(body_html: str, subtitle: str, header_right: str = "每日抽题总结 · 中文解说") -> str:
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: 1280px;
    height: 720px;
    overflow: hidden;
    font-family: "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", -apple-system, sans-serif;
    background: #F5F4EE;
    color: #132A22;
  }}
  .page {{
    width: 1280px;
    height: 720px;
    display: flex;
    flex-direction: column;
  }}
  .header {{
    height: 82px;
    padding: 0 60px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    border-bottom: 1px solid #DCD9CE;
    flex-shrink: 0;
  }}
  .brand {{
    display: flex;
    align-items: baseline;
    gap: 14px;
  }}
  .brand-name {{ font-size: 28px; font-weight: 700; color: #17332A; letter-spacing: 0.4px; }}
  .brand-tag {{ font-size: 16px; color: #546961; }}
  .hdr-right {{ font-size: 16px; color: #546961; }}
  .content {{
    flex: 1;
    padding: 36px 60px 26px 60px;
    display: flex;
    flex-direction: column;
    justify-content: center;
  }}
  .kicker {{
    font-size: 17px;
    font-weight: 600;
    color: #2A644F;
    margin-bottom: 14px;
    letter-spacing: 0.5px;
  }}
  .hero-title {{
    font-size: 56px;
    font-weight: 700;
    line-height: 1.24;
    color: #132A22;
    margin-bottom: 30px;
  }}
  .h2-title {{
    font-size: 38px;
    font-weight: 700;
    line-height: 1.3;
    color: #132A22;
    margin-bottom: 18px;
  }}
  .lead {{
    font-size: 21px;
    line-height: 1.6;
    color: #3D524A;
    margin-bottom: 22px;
  }}
  .divider {{
    height: 1px;
    background: #D8D5C8;
    margin: 22px 0;
  }}
  .three-cols {{
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    gap: 28px;
  }}
  .col-k {{ font-size: 15px; color: #5A7067; margin-bottom: 6px; }}
  .col-v {{ font-size: 24px; font-weight: 600; color: #142D24; }}
  .card {{
    background: #FFFFFF;
    border: 1px solid #DBD8CD;
    border-radius: 16px;
    padding: 28px 34px;
    box-shadow: 0 3px 14px rgba(23,51,42,0.04);
  }}
  .mint {{
    background: #EBF4EE;
    border: 1px solid #C9E1D2;
    border-radius: 12px;
    padding: 16px 22px;
    font-size: 18px;
    color: #173F30;
    line-height: 1.55;
    margin-top: 18px;
  }}
  .mono {{ font-family: "SF Mono", "Menlo", monospace; }}
  .gates-grid {{
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 16px;
    margin-top: 8px;
  }}
  .gate-box {{
    background: #FFFFFF;
    border: 1px solid #D8D5C9;
    border-radius: 12px;
    padding: 18px 22px;
  }}
  .gate-title {{ font-size: 19px; font-weight: 700; color: #164433; margin-bottom: 6px; }}
  .gate-desc {{ font-size: 15px; color: #4A5F57; line-height: 1.5; }}
  .item-list {{
    display: flex;
    flex-direction: column;
    gap: 14px;
  }}
  .proj-card {{
    background: #FFFFFF;
    border: 1px solid #DBD8CD;
    border-left: 6px solid #1B4D3B;
    border-radius: 12px;
    padding: 16px 22px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 18px;
  }}
  .proj-left {{ flex: 1; min-width: 0; }}
  .proj-meta {{ font-size: 14px; color: #2D6651; font-weight: 600; margin-bottom: 4px; }}
  .proj-title {{ font-size: 20px; font-weight: 700; color: #132A22; line-height: 1.35; }}
  .proj-sub {{ font-size: 14px; color: #546961; margin-top: 4px; }}
  .proj-badge {{
    background: #EBF4EE;
    color: #164836;
    font-weight: 700;
    font-size: 15px;
    padding: 8px 16px;
    border-radius: 999px;
    white-space: nowrap;
  }}
  .subbar {{
    height: 92px;
    background: #17332A;
    color: #FFFFFF;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 0 56px;
    text-align: center;
    font-size: 24px;
    font-weight: 500;
    line-height: 1.4;
    flex-shrink: 0;
  }}
</style>
</head>
<body>
  <div class="page">
    <div class="header">
      <div class="brand">
        <span class="brand-name">BidBench</span>
        <span class="brand-tag">AI 标书行业公开评测 · 每日抽题</span>
      </div>
      <div class="hdr-right">{esc(header_right)}</div>
    </div>
    <div class="content">{body_html}</div>
    <div class="subbar">{esc(subtitle)}</div>
  </div>
</body>
</html>
"""


def build_demo_data() -> dict[str, Any]:
    """当不依赖实录数据时使用的标准演示数据结构。"""
    return {
        "mode_label": "流程演示版 · 示例数据",
        "target_date": "2026-11-30",
        "pool_count": 4147,
        "pool_sha256": "demo8b9f3c21e0a4d7721b5c9f1a8e2041f6c3d09e12ab34cd56ef7890123456",
        "drand_round": 6688647,
        "drand_randomness": "09a8153eef0fd2da458656e3affda8cae8f57eacf32631ff83fe0a89bb2d42a3",
        "inspected_count": 5,
        "selected": [
            {"rank": 1, "info_id": 652183862, "area_name": "陕西-西安", "category": "服务", "title": "西安邮电大学充电桩服务项目采购文件", "note": "综合打分 100 分 · 建设运营方案 20 分"},
            {"rank": 2, "info_id": 652336297, "area_name": "黑龙江-牡丹江", "category": "工程", "title": "黑龙江省穆棱市北大沟西河堤防、护岸水毁修复项目", "note": "115 页正式招标文件 · 综合评估法"},
            {"rank": 3, "info_id": 652571929, "area_name": "重庆-渝中区", "category": "货物", "title": "64排CT公开招标项目", "note": "3.3 万字终审招标文件 · 综合评分法"},
            {"rank": 4, "info_id": 652558172, "area_name": "湖北-宜昌", "category": "服务", "title": "点军区“无人机+行业应用”规模化应用项目", "note": "113 页招标文件 · 技术评审占 70 分"},
            {"rank": 5, "info_id": 652556480, "area_name": "江苏-南通", "category": "工程", "title": "启东市2026年城镇老旧小区改造工程", "note": "122 页招标文件含全套图纸 · 综合评估法"},
        ],
    }


def load_run_data(run_dir: Path) -> dict[str, Any]:
    commitment = json.loads((run_dir / "commitment.json").read_text(encoding="utf-8"))
    beacon = json.loads((run_dir / "beacon.json").read_text(encoding="utf-8"))
    report = json.loads((run_dir / "selection-report.json").read_text(encoding="utf-8"))
    selected = []
    for s in report.get("selected", []):
        ev = s.get("evidence", {})
        note_parts = []
        if s.get("page_count"):
            note_parts.append(f"{s['page_count']}{s.get('unit_label', '页')}")
        if ev.get("score_location"):
            note_parts.append(f"{ev['score_location']}含综合评分标准")
        selected.append(
            {
                "rank": s["rank"],
                "info_id": s["info_id"],
                "area_name": s.get("area_name") or "全国",
                "category": s.get("category") or "综合",
                "title": s["title"],
                "note": " · ".join(note_parts) or "四项硬标准全部通过",
            }
        )
    return {
        "mode_label": f"{commitment['target_date']} 公开盲抽总结",
        "target_date": commitment["target_date"],
        "covered_dates": commitment.get("covered_dates") or [commitment["target_date"]],
        "pool_count": commitment["pool_count"],
        "pool_sha256": commitment["pool_sha256"],
        "drand_round": beacon["round"],
        "drand_randomness": beacon["randomness"],
        "inspected_count": len(report.get("inspected", [])),
        "selected": selected,
    }


def build_slides(data: dict[str, Any]) -> list[dict[str, str]]:
    td = data["target_date"]
    covered = data.get("covered_dates") or [td]
    span_str = f"{td} 全天" if len(covered) <= 1 else f"{covered[0]} 至 {covered[-1]}（共 {len(covered)} 天合池）"
    n_pool = data["pool_count"]
    rnd = data["drand_round"]
    n_insp = data["inspected_count"]
    sel = data["selected"]
    n_sel = max(1, len(sel))

    first_three = sel[:3]
    last_two = sel[3:5]
    q_label = "哪份真实招标文件" if n_sel == 1 else f"哪 {n_sel} 份真实招标文件"

    slides: list[dict[str, str]] = [
        {
            "voice": f"本期拿{q_label}同台考 5 家 AI 标书软件？一分钟带你看完 {td} 批次的公开盲抽全过程。",
            "subtitle": f"本期拿{q_label}考 5 家参评软件？一分钟看完 {td} 批次公证盲抽全过程。",
            "body": f"""
              <div class="kicker">{esc(span_str)} / 全国公开招标公告 · {esc(data['mode_label'])}</div>
              <div class="hero-title">本期考哪 {n_sel} 道真实技术标？<br/>公证盲抽一分钟速览</div>
              <div class="divider"></div>
              <div class="three-cols">
                <div><div class="col-k">第一步 · 先交名单</div><div class="col-v">全池 {n_pool:,} 条锁指纹</div></div>
                <div><div class="col-k">第二步 · 再等开奖</div><div class="col-v">全球公证号自动排序</div></div>
                <div><div class="col-k">第三步 · 死标准验件</div><div class="col-v">顺位核验，满 {n_sel} 题即停</div></div>
              </div>
            """,
        },
        {
            "voice": f"第一步，先锁完整候选池。通过外部人人可查的千里马公开接口，拉齐 {span_str} 公开招标、邀请和谈判磋商中带评分标准与技术方案的全部 {n_pool} 条公告，开奖前直接封存指纹并加盖权威时间戳。",
            "subtitle": f"开奖前先把 {span_str} 共 {n_pool:,} 条公开名单和文件指纹钉死，事后改一个字都会穿帮。",
            "body": f"""
              <div class="card">
                <div class="kicker">第一步 · 先锁候选名单（开奖前公开封存）</div>
                <div class="h2-title">{esc(span_str)} 合规招标公告共 {n_pool:,} 条，全部进池</div>
                <div class="lead">口径公开固定：公告类型为「招标公告」、带附件、采购方式为公开/邀请/谈判磋商，且附件正文含评分标准与技术方案要求。不挑行业、不挑金额、不走内部私表。</div>
                <div class="mint">
                  开奖前已封存名单指纹（SHA-256）：<br/>
                  <span class="mono" style="font-size:15px;">{esc(data['pool_sha256'])}</span>
                </div>
              </div>
            """,
        },
        {
            "voice": f"第二步，再等开奖。名单封存后，等待未来一期全球随机信标第 {rnd} 期开出，双公开节点核对一致，将全部 {n_pool} 条等概率打乱排号，谁也猜不到、改不了。",
            "subtitle": f"等未来一期全球公证号（drand 第 {rnd} 期）双节点核验开奖，{n_pool:,} 条严格等概率排号。",
            "body": f"""
              <div class="card">
                <div class="kicker">第二步 · 先交卷、后开奖（全宇宙无法提前预测）</div>
                <div class="h2-title">全球公开随机号第 {rnd} 期双节点验签通过</div>
                <div class="lead">先后顺序锁死：名单在开奖前已经封存，开奖后由开源脚本唯一算出全量排序。任何人用同一名单和期号重算，顺位一模一样。</div>
                <div class="mint">
                  双节点一致（api.drand.sh &amp; api2.drand.sh）· 公开随机值：<br/>
                  <span class="mono" style="font-size:15px;">{esc(data['drand_randomness'])}</span>
                </div>
              </div>
            """,
        },
        {
            "voice": f"第三步，按顺位逐条开原件，只看五条死标准：真招标文件、明确编技术标、带综合评分表、可读不重复、且排除明文总预算低于三十万元的零星采购。本期核验 {n_insp} 条、命中第 {n_sel} 题即刻止步。",
            "subtitle": f"只看 5 条纸面死标准（含总预算 ≥30 万下限，未公开/费率标正常放行）：顺位核验 {n_insp} 条即止步。",
            "body": f"""
              <div class="kicker">第三步 · 五条纸面死标准逐条验件（共验 {n_insp} 条，命中 {len(sel)} 题即停）</div>
              <div class="gates-grid">
                <div class="gate-box"><div class="gate-title">1. 真招标文件正文</div><div class="gate-desc">排除仅公告、操作手册、结果公示或须去平台另行领取的废件。</div></div>
                <div class="gate-box"><div class="gate-title">2. 明确要求编技术标</div><div class="gate-desc">正文明确要求编写技术方案、施工组织设计或服务方案，且含采购需求。</div></div>
                <div class="gate-box"><div class="gate-title">3. 自带技术评分标准</div><div class="gate-desc">采用综合评分法并附打分表，后续评委直接按甲方原表打分，杜绝自定权重。</div></div>
                <div class="gate-box"><div class="gate-title">4 &amp; 5. 可读去重 + 预算 ≥30 万</div><div class="gate-desc">跨平台可读、同采购人去重；仅跳过明文总预算 &lt;30 万的小微单（未公开/费率标放行，不设上限）。</div></div>
              </div>
            """,
        },
    ]

    if first_three and not last_two:
        cards_html = "\n".join(
            f"""
            <div class="proj-card">
              <div class="proj-left">
                <div class="proj-meta">中签真题 · 抽签顺位 #{item['rank']} · 千里马 ID {item['info_id']} · {esc(item['area_name'])}</div>
                <div class="proj-title">{esc(item['title'][:46])}</div>
                <div class="proj-sub">{esc(item['note'])}</div>
              </div>
              <div class="proj-badge">{esc(item['category'])}</div>
            </div>
            """
            for item in first_three
        )
        lead_item = first_three[0]
        v_text = (
            f"来看本期唯一中签真题：顺位第 {lead_item['rank']} 号，来自 {lead_item['area_name']} 的 {lead_item['title'][:26]}，已核实正式招标正文与综合评分表，即将交由全部 5 家参评 AI 标书软件同台实测。"
            if len(first_three) == 1
            else f"来看本期中签的 {len(first_three)} 道真题，均已核实正式招标正文与甲方综合评分表，即将交由全部参评 AI 标书软件同台实测。"
        )
        slides.append(
            {
                "voice": v_text,
                "subtitle": f"本期正式中签真题（共 {len(first_three)} 题）：开测前先锁采分表时间戳，再启动 5 家软件同台生成。",
                "body": f"""
                  <div class="kicker">本期正式中签真题（共 {len(first_three)} 题）</div>
                  <div class="item-list">{cards_html}</div>
                  <div class="mint">下一步：原始招标文件哈希与事前采分表将先加盖权威时间戳公章锁定，随后全部 5 家参评 AI 标书软件同台零人工改字生成。</div>
                """,
            }
        )
    elif first_three:
        cards_html = "\n".join(
            f"""
            <div class="proj-card">
              <div class="proj-left">
                <div class="proj-meta">第 {i} 题 · 抽签顺位 #{item['rank']} · 千里马 ID {item['info_id']} · {esc(item['area_name'])}</div>
                <div class="proj-title">{esc(item['title'][:46])}</div>
                <div class="proj-sub">{esc(item['note'])}</div>
              </div>
              <div class="proj-badge">{esc(item['category'])}</div>
            </div>
            """
            for i, item in enumerate(first_three, 1)
        )
        names = "、".join(f"第{i}题{item['area_name'].split('-')[0]}项目" for i, item in enumerate(first_three, 1))
        slides.append(
            {
                "voice": f"来看入选的前三道真题：{names}，均已核实正式招标正文与甲方综合评分表。",
                "subtitle": "本期入选前 3 题一览（均已核对正式招标文件正文与综合评分表）。",
                "body": f"""
                  <div class="kicker">本期正式入选题目（1 / 2）</div>
                  <div class="item-list">{cards_html}</div>
                """,
            }
        )
        cards_html_2 = "\n".join(
            f"""
            <div class="proj-card">
              <div class="proj-left">
                <div class="proj-meta">第 {i} 题 · 抽签顺位 #{item['rank']} · 千里马 ID {item['info_id']} · {esc(item['area_name'])}</div>
                <div class="proj-title">{esc(item['title'][:46])}</div>
                <div class="proj-sub">{esc(item['note'])}</div>
              </div>
              <div class="proj-badge">{esc(item['category'])}</div>
            </div>
            """
            for i, item in enumerate(last_two, 4)
        )
        cats = "、".join(sorted({x["category"] for x in sel}))
        provinces = len({x["area_name"].split("-")[0] for x in sel})
        slides.append(
            {
                "voice": f"其余题目同样按序通过。共 {len(sel)} 道随机真题覆盖 {provinces} 个省市，即将同步交由全部参评软件开始全自动生成。",
                "subtitle": f"其余题目同样按序核验通过：自然横跨 {provinces} 个省市、覆盖 {cats} 类型。",
                "body": f"""
                  <div class="kicker">本期正式入选题目（2 / 2）</div>
                  <div class="item-list">{cards_html_2}</div>
                  <div class="mint">下一步：原始招标文件与事前采分表已封包锁定，全部参评 AI 标书软件即将同步启动全自动生成，杜绝提前泄题。</div>
                """,
            }
        )

    slides.append(
        {
            "voice": "完整名单、附件指纹和一镜到底全程实录已随复核包公开，运行复算脚本十秒即可独立验证，欢迎监督。",
            "subtitle": "全程实录、原始名单与附件指纹已公开，运行 python3 recheck.py --online 10 秒即可独立复算。",
            "body": """
              <div class="card">
                <div class="kicker">公开复核与异议监督</div>
                <div class="h2-title">不必相信口头承诺，欢迎任何人十秒复算</div>
                <div class="three-cols" style="margin-top:20px;">
                  <div><div class="col-k">一镜到底铁证</div><div class="col-v">全程实录.mp4</div></div>
                  <div><div class="col-k">全量名单与底证</div><div class="col-v">pool.csv + 原附件指纹</div></div>
                  <div><div class="col-k">十秒离线+联网复算</div><div class="col-v mono" style="font-size:19px;">recheck.py --online</div></div>
                </div>
                <div class="mint">如对任意跳过记录、名单完整性或开奖排序有异议，欢迎在腾讯 CNB 公开仓库（cnb.cool/bidbench2026/bidbench）提交 Issue，所有核查永久留痕。</div>
              </div>
            """,
        }
    )
    return slides


def generate_summary_video(data: dict[str, Any], out_mp4: Path, out_srt: Path) -> float:
    slides = build_slides(data)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bidbench_summary_") as tmp:
        tmp_dir = Path(tmp)
        seg_files: list[Path] = []
        srt_entries: list[str] = []
        cursor = 0.0

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 1280, "height": 720})

            for idx, sl in enumerate(slides, 1):
                img_path = tmp_dir / f"slide_{idx:02d}.png"
                aud_path = tmp_dir / f"slide_{idx:02d}.m4a"
                seg_path = tmp_dir / f"seg_{idx:02d}.mp4"

                full_html = wrap_slide_html(sl["body"], sl["subtitle"], data["mode_label"])
                page.set_content(full_html, wait_until="load")
                page.screenshot(path=str(img_path))

                aud_dur = synth_voice(sl["voice"], aud_path)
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
                        str(img_path),
                        "-i",
                        str(aud_path),
                        "-t",
                        f"{seg_dur:.3f}",
                        "-vf",
                        "fade=t=in:st=0:d=0.25",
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
                        str(seg_path),
                    ],
                    check=True,
                )
                seg_files.append(seg_path)
                srt_entries.append(
                    f"{idx}\n{fmt_srt_ts(cursor)} --> {fmt_srt_ts(cursor + aud_dur)}\n{sl['subtitle']}\n"
                )
                cursor += seg_dur

            browser.close()

        concat_txt = tmp_dir / "concat.txt"
        concat_txt.write_text("\n".join(f"file '{sf.as_posix()}'" for sf in seg_files), encoding="utf-8")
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
                str(concat_txt),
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

    out_srt.write_text("\n".join(srt_entries), encoding="utf-8")
    return probe_duration(out_mp4)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, help="当日抽题复核包目录（含 commitment.json / beacon.json / selection-report.json）")
    parser.add_argument("--demo", action="store_true", help="使用内置演示数据生成总结录像")
    parser.add_argument("--out-dir", type=Path, help="输出目录（默认与 run-dir 相同）")
    args = parser.parse_args()

    if args.demo:
        data = build_demo_data()
        out_dir = args.out_dir or Path("runs/demo_summary")
    elif args.run_dir:
        data = load_run_data(args.run_dir)
        out_dir = args.out_dir or args.run_dir
    else:
        parser.error("请指定 --run-dir <复核包目录> 或 --demo")

    out_mp4 = out_dir / "总结录像.mp4"
    out_srt = out_dir / "总结录像.srt"
    dur = generate_summary_video(data, out_mp4, out_srt)
    print(f"已生成总结录像：{out_mp4}（时长 {dur:.1f} 秒）与字幕 {out_srt}")


if __name__ == "__main__":
    main()
