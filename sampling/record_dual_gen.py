#!/usr/bin/env python3
"""BidBench v2.0 五家 AI 标书软件同台全自动生成原速录屏守护进程（零 Runtime.enable 侵入版）。

核心加固：
1. 动态读取 `--case-dir` 下的 `case-config.json`（场次号 `#001`、真实招标题目、统一 250 页顶配档位），彻底清除历史演练硬编码；
2. 直接通过 Chrome `/json/list` + 纯原生 WebSocket 发送单条 `Page.captureScreenshot`，**绝不调用 Playwright `connect_over_cdp` 或 `Runtime.enable`**，
   100% 保护常驻 Chrome Keychain 登录态，且绝不触发 `xqmeta.com`（智标领航 Meta·X）前端反调试拦截；
3. 按 1:1 真实墙钟时间将 5 家实时画面 + 第 6 格场次公证信息面板合成为 1920x1080 H.264 MP4，当 `--state-json` 写入 `{"stop": true}` 时优雅落盘。
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import socket
import struct
import subprocess
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

CST = timezone(timedelta(hours=8))
FFMPEG = "/opt/homebrew/bin/ffmpeg"
FONT_CANDIDATES = (
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/PingFang.ttc",
)

VENDOR_SLOTS: tuple[tuple[str, str, tuple[str, ...], tuple[int, int, int]], ...] = (
    ("xique", "喜鹊标书AI", ("xiquebiaoshu.com",), (29, 74, 58)),
    ("lianqi", "链企AI", ("biaoshu.lianqiai.cn", "lianqiai.cn"), (32, 60, 86)),
    ("taitoubiao", "钛投标", ("taitoubiao.com",), (78, 52, 46)),
    ("xiaoxiao", "小晓AI标书精灵", ("xiaoxiaoai.cn",), (49, 62, 80)),
    ("zblh", "智标领航 (Meta·X)", ("xqmeta.com", "zblh.cn"), (58, 48, 78)),
)


def load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for fp in FONT_CANDIDATES:
        if Path(fp).exists():
            try:
                return ImageFont.truetype(fp, size)
            except Exception:
                continue
    return ImageFont.load_default()


def _ws_capture_jpeg_zero_runtime(ws_url: str, timeout: float = 2.8) -> bytes | None:
    """纯原生 RFC 6455 客户端仅发送单条 Page.captureScreenshot，零 Runtime.enable 注入。"""
    parsed = urllib.parse.urlparse(ws_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 9222
    path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    key = base64.b64encode(os.urandom(16)).decode("ascii")

    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(req.encode("ascii"))
        hdr = b""
        while b"\r\n\r\n" not in hdr:
            chunk = sock.recv(4096)
            if not chunk:
                return None
            hdr += chunk
        buf = hdr.split(b"\r\n\r\n", 1)[1]

        payload = json.dumps(
            {"id": 1, "method": "Page.captureScreenshot", "params": {"format": "jpeg", "quality": 78}}
        ).encode("utf-8")
        mask = os.urandom(4)
        plen = len(payload)
        frame = bytearray([0x81])
        if plen < 126:
            frame.append(0x80 | plen)
        elif plen < 65536:
            frame.append(0x80 | 126)
            frame.extend(struct.pack("!H", plen))
        else:
            frame.append(0x80 | 127)
            frame.extend(struct.pack("!Q", plen))
        frame.extend(mask)
        frame.extend(bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))
        sock.sendall(bytes(frame))

        def _read_exact(n: int) -> bytes:
            nonlocal buf
            while len(buf) < n:
                more = sock.recv(65536)
                if not more:
                    raise EOFError("ws closed")
                buf += more
            out, buf = buf[:n], buf[n:]
            return out

        def _send_masked_frame(opcode_byte: int, data: bytes) -> None:
            m = os.urandom(4)
            dlen = len(data)
            fr = bytearray([0x80 | (opcode_byte & 0x0F)])
            if dlen < 126:
                fr.append(0x80 | dlen)
            elif dlen < 65536:
                fr.append(0x80 | 126)
                fr.extend(struct.pack("!H", dlen))
            else:
                fr.append(0x80 | 127)
                fr.extend(struct.pack("!Q", dlen))
            fr.extend(m)
            fr.extend(bytes(b ^ m[i % 4] for i, b in enumerate(data)))
            sock.sendall(bytes(fr))

        text_chunks: list[bytes] = []
        collecting_text = False
        while True:
            b0, b1 = _read_exact(2)
            fin = (b0 & 0x80) != 0
            opcode = b0 & 0x0F
            masked = (b1 & 0x80) != 0
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", _read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", _read_exact(8))[0]
            mkey = _read_exact(4) if masked else b""
            body = _read_exact(length)
            if masked:
                body = bytes(b ^ mkey[i % 4] for i, b in enumerate(body))
            if opcode == 0x8:
                return None
            if opcode == 0x9:
                _send_masked_frame(0xA, body)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x1:
                text_chunks = [body]
                collecting_text = True
            elif opcode == 0x0 and collecting_text:
                text_chunks.append(body)
            else:
                collecting_text = False
                text_chunks = []
                continue

            if fin and collecting_text:
                full_msg = b"".join(text_chunks)
                collecting_text = False
                text_chunks = []
                try:
                    msg = json.loads(full_msg.decode("utf-8", errors="ignore"))
                except json.JSONDecodeError:
                    continue
                if msg.get("id") == 1:
                    b64_img = (msg.get("result") or {}).get("data")
                    return base64.b64decode(b64_img) if b64_img else None


def _list_cdp_pages(cdp_http: str) -> list[dict[str, Any]]:
    try:
        with urllib.request.urlopen(f"{cdp_http.rstrip('/')}/json/list", timeout=2.0) as resp:
            items = json.loads(resp.read().decode("utf-8"))
        return [t for t in items if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    except Exception:
        return []


def main() -> None:
    parser = argparse.ArgumentParser(description="BidBench v2.0 五家同台生成零侵入原速录屏器")
    parser.add_argument("--out-mp4", type=Path, required=True)
    parser.add_argument("--state-json", type=Path, required=True)
    parser.add_argument("--case-dir", type=Path, default=None, help="场次目录（自动读取 case-config.json 题号与标题）")
    parser.add_argument("--title", default="", help="可选：自定义顶部标题")
    parser.add_argument("--cdp", default="http://127.0.0.1:9222")
    args = parser.parse_args()

    match_header = args.title.strip()
    input_file_label = "招标原件 PDF"
    if args.case_dir and (args.case_dir / "case-config.json").is_file():
        cfg = json.loads((args.case_dir / "case-config.json").read_text(encoding="utf-8"))
        seq = cfg.get("match_seq")
        seq_lbl = f"#{int(seq):03d}" if seq is not None else str(cfg.get("case_id") or "")
        ptitle = str(cfg.get("project_title") or cfg.get("case_id") or "")[:34]
        if not match_header:
            match_header = f"BidBench v2.0 真题实测 {seq_lbl}｜{ptitle} · 五家同台生成实录"
        input_file_label = str(cfg.get("input_file") or cfg.get("input_pdf") or input_file_label)
    if not match_header:
        match_header = "BidBench v2.0 公开真题实测｜五家 AI 标书软件同台全自动生成实录"

    args.out_mp4.parent.mkdir(parents=True, exist_ok=True)
    if not args.state_json.exists():
        args.state_json.write_text(
            json.dumps({"stop": False, "vendors": {}}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    W, H = 1920, 1080
    TILE_W, TILE_H = 620, 446
    f_title = load_font(21)
    f_sub = load_font(15)
    f_small = load_font(13)

    ff_cmd = [
        FFMPEG,
        "-y",
        "-v",
        "error",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "-framerate",
        "1",
        "-i",
        "-",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "21",
        "-pix_fmt",
        "yuv420p",
        "-r",
        "12",
        "-movflags",
        "+faststart",
        str(args.out_mp4),
    ]
    ff = subprocess.Popen(ff_cmd, stdin=subprocess.PIPE)
    assert ff.stdin is not None

    last_imgs = {vid: Image.new("RGB", (TILE_W, TILE_H - 34), (246, 245, 240)) for vid, _, _, _ in VENDOR_SLOTS}
    grid_coords = [
        (15, 66),
        (650, 66),
        (1285, 66),
        (15, 526),
        (650, 526),
        (1285, 526),
    ]

    t0 = time.monotonic()
    frames_emitted = 0
    try:
        while True:
            st: dict[str, Any] = {}
            try:
                st = json.loads(args.state_json.read_text(encoding="utf-8"))
            except Exception:
                pass
            v_statuses: dict[str, str] = st.get("vendors") or {}

            pages = _list_cdp_pages(args.cdp)
            for vid, _, domains, _ in VENDOR_SLOTS:
                matched = [
                    pg
                    for pg in pages
                    if any(dom in str(pg.get("url") or "").lower() for dom in domains)
                ]
                if matched:
                    try:
                        raw_jpg = _ws_capture_jpeg_zero_runtime(str(matched[0]["webSocketDebuggerUrl"]))
                    except Exception:
                        raw_jpg = None
                    if raw_jpg:
                        try:
                            im = Image.open(io.BytesIO(raw_jpg)).convert("RGB")
                            last_imgs[vid] = im.resize((TILE_W, TILE_H - 34), Image.Resampling.LANCZOS)
                        except Exception:
                            pass

            canvas = Image.new("RGB", (W, H), (238, 236, 228))
            draw = ImageDraw.Draw(canvas)

            draw.rectangle([0, 0, W, 54], fill=(23, 51, 42))
            now_str = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
            elapsed = int(time.monotonic() - t0)
            el_str = f"{elapsed // 60:02d}:{elapsed % 60:02d}"
            draw.text((20, 15), match_header, fill=(245, 244, 238), font=f_title)
            draw.text((1430, 17), f"北京时间 {now_str}  |  原速已录 {el_str}", fill=(176, 226, 204), font=f_sub)

            for idx, (vid, vname, _, hdr_rgb) in enumerate(VENDOR_SLOTS):
                gx, gy = grid_coords[idx]
                draw.rectangle([gx, gy, gx + TILE_W, gy + 34], fill=hdr_rgb)
                vst = v_statuses.get(vid) or st.get(f"{vid}_status") or "生成中 / 监控中"
                draw.text((gx + 10, gy + 8), f"{vname}（顶配 · 250页）｜ {vst[:24]}", fill=(255, 255, 255), font=f_sub)
                canvas.paste(last_imgs[vid], (gx, gy + 34))
                draw.rectangle([gx, gy + 34, gx + TILE_W, gy + TILE_H], outline=(195, 192, 180), width=1)

            # 第 6 格：场次操作纪律与交卷存证实时状态栏
            ix, iy = grid_coords[5]
            draw.rectangle([ix, iy, ix + TILE_W, iy + TILE_H], fill=(250, 249, 246), outline=(195, 192, 180), width=1)
            draw.rectangle([ix, iy, ix + TILE_W, iy + 34], fill=(38, 43, 50))
            draw.text((ix + 10, iy + 8), "v2.0 冻结协议现场公证状态栏", fill=(255, 255, 255), font=f_sub)
            info_lines = [
                f"• 招标输入原件：{input_file_label[:38]}",
                "• 统一档位设置：各家公开商用最高档位 · 250 页 · 明标",
                "• 零人工干预：不改提示词、不手调大纲、不改正文一字",
                "• 时限纪律：开奖 20 分钟内发起，平台受理起 120 分钟结算",
                "• 防特供锁证：导出即时锁定任务号与 .docx SHA-256 指纹",
                f"• 现场备注：{str(st.get('note') or '五家同台并行生成中')[:36]}",
            ]
            for l_i, ln in enumerate(info_lines):
                draw.text((ix + 16, iy + 56 + l_i * 42), ln, fill=(45, 55, 65), font=f_sub)

            draw.rectangle([0, 990, W, H], fill=(228, 225, 214))
            draw.text(
                (20, 1005),
                "BidBench v2.0 公开可审计技术标评测：先锁加盐名单指纹 -> 直播发起五家生成 -> 导出即时锁卷揭题 -> GitHub 云端无状态隔离盲评",
                fill=(68, 86, 78),
                font=f_small,
            )

            buf = io.BytesIO()
            canvas.save(buf, format="JPEG", quality=86)
            jpg_bytes = buf.getvalue()

            target_frames = max(frames_emitted + 1, int(time.monotonic() - t0) + 1)
            repeats = min(target_frames - frames_emitted, 5)
            for _ in range(repeats):
                ff.stdin.write(jpg_bytes)
                frames_emitted += 1

            if st.get("stop"):
                for _ in range(2):
                    ff.stdin.write(jpg_bytes)
                print(f"Recorder stopping cleanly at {frames_emitted}s -> {args.out_mp4}", flush=True)
                break

            next_tick = t0 + frames_emitted
            slp = next_tick - time.monotonic()
            if slp > 0.02:
                time.sleep(slp)
    finally:
        ff.stdin.close()
        ff.wait(timeout=30)


if __name__ == "__main__":
    main()
