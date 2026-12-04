#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
YouTube ReUp Pro V12 — Local Automation Bridge (yt-dlp + FFmpeg 9:16 Engine)
Zero external pip packages required (100% Python 3 Standard Library).
Serves index.html on http://127.0.0.1:8765/ AND exposes /api/* with full CORS + Private Network Access
so even GitHub Pages or localhost can connect seamlessly.
"""

import base64
import json
import mimetypes
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("REUP_BRIDGE_PORT", "8765"))
BASE_DIR = Path(__file__).resolve().parent
WORK_DIR = BASE_DIR / "workspace_v12"
SOURCE_DIR = WORK_DIR / "sources"
RENDER_DIR = WORK_DIR / "renders_916"
PLAYLIST_DIR = WORK_DIR / "playlists"
TEMP_DIR = WORK_DIR / "tmp"

for d in (WORK_DIR, SOURCE_DIR, RENDER_DIR, PLAYLIST_DIR, TEMP_DIR):
    d.mkdir(parents=True, exist_ok=True)

JOBS_LOCK = threading.Lock()
JOBS = {}  # jobId -> dict


def find_bin(name):
    # Ensure Homebrew /usr/local/bin & /opt/homebrew/bin are searched on macOS GUI launches
    extra_paths = ["/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local" / "bin")]
    env_path = os.environ.get("PATH", "")
    merged = os.pathsep.join(extra_paths + [env_path])
    return shutil.which(name, path=merged)


def detect_capabilities():
    ytdlp = find_bin("yt-dlp")
    ffmpeg = find_bin("ffmpeg")
    ffprobe = find_bin("ffprobe")
    hw_accel = "libx264"
    has_ass = False
    has_drawtext = False

    if ffmpeg:
        try:
            enc = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=5)
            if platform.system() == "Darwin" and "h264_videotoolbox" in enc.stdout:
                hw_accel = "h264_videotoolbox"
            elif "h264_nvenc" in enc.stdout and platform.system() == "Windows":
                # Keep libx264 default on Windows unless NVENC verified, safe fallback in render
                hw_accel = "libx264"
            flt = subprocess.run([ffmpeg, "-hide_banner", "-filters"], capture_output=True, text=True, timeout=5)
            has_ass = bool(re.search(r"\bass\b", flt.stdout))
            has_drawtext = bool(re.search(r"\bdrawtext\b", flt.stdout))
        except Exception:
            pass

    cpu_cores = os.cpu_count() or 4
    cpu_model = platform.processor() or platform.machine()
    if platform.system() == "Darwin":
        try:
             brand = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True, timeout=2)
             if brand.stdout.strip():
                 cpu_model = brand.stdout.strip()
        except Exception:
            pass
    parallel_workers = 3 if (hw_accel == "h264_videotoolbox" and cpu_cores >= 8) else (2 if cpu_cores >= 6 else 1)

    return {
        "ytdlp": bool(ytdlp),
        "ytdlpPath": ytdlp or "",
        "ffmpeg": bool(ffmpeg),
        "ffmpegPath": ffmpeg or "",
        "ffprobe": bool(ffprobe),
        "hwAccel": hw_accel,
        "cpuModel": f"{cpu_model} ({cpu_cores} nhân)",
        "parallelWorkers": parallel_workers,
        "hasAss": has_ass,
        "hasDrawtext": has_drawtext,
        "platform": platform.system(),
        "sourceDir": str(SOURCE_DIR),
        "renderDir": str(RENDER_DIR),
    }


CAPS = detect_capabilities()


def clean_video_id(url_or_id):
    s = str(url_or_id or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", s):
        return s
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})", s)
    return m.group(1) if m else re.sub(r"[^A-Za-z0-9_-]", "_", s)[:32] or "video"


def safe_slug(text, max_len=42):
    s = re.sub(r"[^\w\s-]", "", str(text or ""), flags=re.UNICODE).strip()
    s = re.sub(r"[\s_-]+", "_", s)
    return (s[:max_len] or "clip").strip("_")


def parse_vtt_or_srt(raw_text):
    """Parse VTT or SRT subtitle text into clean deduplicated [{start, end, text}] cues."""
    if not raw_text:
        return []
    lines = raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    cues = []
    time_re = re.compile(
        r"((?:\d{1,2}:)?\d{2}:\d{2}[\.,]\d{1,3})\s*-->\s*((?:\d{1,2}:)?\d{2}:\d{2}[\.,]\d{1,3})"
    )

    def to_sec(ts):
        ts = ts.replace(",", ".")
        parts = ts.split(":")
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        return int(parts[0]) * 60 + float(parts[1])

    i = 0
    n = len(lines)
    while i < n:
        m = time_re.search(lines[i])
        if m:
            start = round(to_sec(m.group(1)), 2)
            end = round(to_sec(m.group(2)), 2)
            i += 1
            buf = []
            while i < n and lines[i].strip() != "" and not time_re.search(lines[i]):
                # Strip VTT inline tags like <00:00:01.200><c>word</c>
                clean_line = re.sub(r"<[^>]+>", "", lines[i]).strip()
                if clean_line and not clean_line.startswith("Kind:") and not clean_line.startswith("Language:"):
                    buf.append(clean_line)
                i += 1
            txt = " ".join(buf).strip()
            txt = re.sub(r"\s+", " ", txt)
            if txt and end > start:
                # Deduplicate rolling YouTube auto-caption lines
                if cues and (txt == cues[-1]["text"] or cues[-1]["text"].endswith(txt)):
                    cues[-1]["end"] = max(cues[-1]["end"], end)
                elif cues and txt.startswith(cues[-1]["text"]) and (start - cues[-1]["start"]) < 2.5:
                    cues[-1]["text"] = txt
                    cues[-1]["end"] = max(cues[-1]["end"], end)
                else:
                    cues.append({"start": start, "end": end, "text": txt})
        else:
            i += 1
    return cues


def extract_golden_peaks(heatmap, duration, target_len=68):
    """Find top non-overlapping 62-90s windows around YouTube Most Replayed peaks."""
    if not heatmap or not isinstance(heatmap, list):
        return []
    dur = max(float(duration or 0), 90.0)
    pts = sorted(
        [p for p in heatmap if isinstance(p, dict) and p.get("value") is not None],
        key=lambda x: float(x.get("value", 0)),
        reverse=True,
    )
    picks = []
    for p in pts:
        center = (float(p.get("start_time", 0)) + float(p.get("end_time", 0))) / 2.0
        # Place peak ~18 seconds into the clip so viewer gets buildup + immediate payoff!
        st = int(max(0, min(dur - target_len, round(center - 18))))
        en = int(min(dur, st + target_len))
        if en - st < 55:
            continue
        if any(abs(st - existing["start"]) < 45 for existing in picks):
            continue
        picks.append({
            "start": st,
            "end": en,
            "peakSec": int(round(center)),
            "intensity": round(float(p.get("value", 0)) * 100, 1),
        })
        if len(picks) >= 5:
            break
    return sorted(picks, key=lambda x: x["intensity"], reverse=True)


def create_job(kind, title=""):
    jid = "job_" + uuid.uuid4().hex[:10]
    job = {
        "id": jid,
        "kind": kind,
        "title": title,
        "status": "running",
        "progress": 2,
        "message": "Đang khởi tạo tiến trình...",
        "outputs": [],
        "streamUrl": "",
        "error": "",
        "createdAt": time.time(),
    }
    with JOBS_LOCK:
        JOBS[jid] = job
    return job


def update_job(jid, **kwargs):
    with JOBS_LOCK:
        if jid in JOBS:
            JOBS[jid].update(kwargs)


def run_download_playlist_worker(jid, pl_id, pl_title, urls):
    ytdlp = find_bin("yt-dlp")
    ffmpeg = find_bin("ffmpeg")
    if not ytdlp:
        update_job(jid, status="error", error="Chưa cài đặt yt-dlp trên máy.")
        return

    dest_dir = PLAYLIST_DIR / pl_title
    dest_dir.mkdir(parents=True, exist_ok=True)
    out_tmpl = str(dest_dir / "%(playlist_index)03d - %(title).70s [%(id)s].%(ext)s")
    fmt = "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best"

    cmd = [ytdlp, "--newline", "--ignore-errors", "--concurrent-fragments", "8", "-f", fmt, "--merge-output-format", "mp4", "-o", out_tmpl]
    if ffmpeg:
        cmd.extend(["--ffmpeg-location", str(Path(ffmpeg).parent)])

    if urls and isinstance(urls, list):
        out_tmpl_list = str(dest_dir / "%(autonumber)03d - %(title).70s [%(id)s].%(ext)s")
        cmd[cmd.index("-o") + 1] = out_tmpl_list
        cmd.extend([str(u) for u in urls[:300]])
    else:
        cmd.extend(["--yes-playlist", f"https://www.youtube.com/playlist?list={pl_id}"])

    update_job(jid, progress=8, message=f"Đang tải trọn bộ Playlist vào {dest_dir.name}...")
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        item_re = re.compile(r"Downloading item (\d+) of (\d+)")
        for line in proc.stdout:
            s = line.strip()
            m = item_re.search(s)
            if m:
                cur_i, tot_i = int(m.group(1)), max(1, int(m.group(2)))
                pct = min(98, int((cur_i / tot_i) * 95))
                update_job(jid, progress=pct, message=f"Đang tải tập {cur_i}/{tot_i} vào {dest_dir.name}...")
        proc.wait()
        mp4_cnt = len(list(dest_dir.glob("*.mp4")))
        update_job(
            jid,
            status="done",
            progress=100,
            message=f"✅ Đã tải xong {mp4_cnt} video vào thư mục playlists/{dest_dir.name}!",
        )
    except Exception as e:
        update_job(jid, status="error", error=str(e))


def run_download_source_worker(jid, url, vid_id, max_height=1080):
    ytdlp = find_bin("yt-dlp")
    ffmpeg = find_bin("ffmpeg")
    if not ytdlp:
        update_job(jid, status="error", error="Chưa cài đặt yt-dlp trên máy.")
        return

    target_mp4 = SOURCE_DIR / f"{vid_id}.mp4"
    if target_mp4.exists() and target_mp4.stat().st_size > 200_000:
        update_job(
            jid,
            status="done",
            progress=100,
            message="Video gốc đã có sẵn trong bộ nhớ đệm máy tính!",
            streamUrl=f"http://127.0.0.1:{PORT}/api/media/source/{vid_id}.mp4",
            localPath=str(target_mp4),
        )
        return

    update_job(jid, progress=10, message=f"Đang tải video gốc ({max_height}p MP4) bằng yt-dlp...")
    out_tmpl = str(SOURCE_DIR / f"{vid_id}.%(ext)s")
    fmt = f"bestvideo[height<={int(max_height)}][ext=mp4]+bestaudio[ext=m4a]/best[height<={int(max_height)}][ext=mp4]/best"
    cmd = [
        ytdlp,
        "--no-playlist",
        "--newline",
        "--concurrent-fragments",
        "8",
        "-f",
        fmt,
        "--merge-output-format",
        "mp4",
        "-o",
        out_tmpl,
    ]
    if ffmpeg:
        cmd.extend(["--ffmpeg-location", str(Path(ffmpeg).parent)])
    cmd.append(url)

    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        pct_re = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%")
        last_lines = []
        for line in proc.stdout:
            s = line.strip()
            if s:
                last_lines.append(s)
                if len(last_lines) > 12:
                    last_lines.pop(0)
            m = pct_re.search(s)
            if m:
                pct = min(96, max(10, int(float(m.group(1)) * 0.9)))
                update_job(jid, progress=pct, message=f"Đang tải video gốc: {m.group(1)}%...")
        proc.wait()
        if proc.returncode != 0 or not target_mp4.exists():
            err_tail = " | ".join(last_lines[-3:]) if last_lines else f"Exit {proc.returncode}"
            update_job(jid, status="error", error=f"yt-dlp lỗi: {err_tail}")
            return

        update_job(
            jid,
            status="done",
            progress=100,
            message="Đã tải xong MP4 gốc & nạp vào Phòng Cắt 9:16!",
            streamUrl=f"http://127.0.0.1:{PORT}/api/media/source/{vid_id}.mp4",
            localPath=str(target_mp4),
        )
    except Exception as e:
        update_job(jid, status="error", error=str(e))


def build_ffmpeg_916_cmd(
    ffmpeg_bin,
    src_mp4,
    out_mp4,
    start_sec,
    dur_sec,
    settings,
    overlay_png_path,
    sub_png_items,
    encoder="libx264",
):
    """
    Universal FFmpeg 9:16 Transformative Filtergraph (1080x1920, 30fps).
    Uses ONLY universal core filters (scale, crop, pad, boxblur, eq, hflip, overlay, atempo, asetrate)
    so it runs on 100% of FFmpeg builds (including Homebrew FFmpeg 9 without libass/drawtext)!
    """
    layout = settings.get("layout", "blur")
    grade = settings.get("grade", "punch")
    speed = float(settings.get("speed", 1.04) or 1.0)
    speed = max(0.8, min(1.5, speed))
    mirror = bool(settings.get("mirror", False))
    pitch_shift = bool(settings.get("pitchShift", False))
    prog_bar = settings.get("progBar", True) is not False

    eq_map = {
        "punch": "eq=contrast=1.12:saturation=1.15:brightness=0.02",
        "warm": "eq=contrast=1.08:saturation=1.18:gamma_r=1.06:gamma_b=0.96",
        "cold": "eq=contrast=1.12:saturation=0.92:gamma_b=1.08",
        "vivid": "eq=contrast=1.15:saturation=1.30",
        "none": "eq=contrast=1.0",
    }
    grade_flt = eq_map.get(grade, eq_map["punch"])
    mirror_flt = ",hflip" if mirror else ""

    out_dur = max(3.0, round(dur_sec / speed, 2))

    # Inputs:
    # [0:v] / [0:a] -> source video trimmed with fast input -ss
    # [1:v] -> optional static 1080x1920 RGBA hook banner + watermark PNG
    # [2..N:v] -> optional timed subtitle PNG sprites (1080x320 RGBA)
    cmd = [
        ffmpeg_bin,
        "-y",
        "-ss",
        f"{start_sec:.2f}",
        "-t",
        f"{dur_sec:.2f}",
        "-i",
        str(src_mp4),
    ]

    input_idx = 1
    banner_idx = None
    if overlay_png_path and Path(overlay_png_path).exists():
        cmd.extend(["-i", str(overlay_png_path)])
        banner_idx = input_idx
        input_idx += 1

    sub_inputs = []
    for sp in sub_png_items:
        if sp.get("path") and Path(sp["path"]).exists():
            cmd.extend(["-i", str(sp["path"])])
            sub_inputs.append({"idx": input_idx, "start": sp["start"], "end": sp["end"], "y": sp.get("y", 1320)})
            input_idx += 1

    vf_parts = []
    # Step 1: Speed-adjust video timestamps cleanly first so all overlay times match output clock!
    vf_parts.append(f"[0:v]setpts=PTS/{speed:.4f},fps=30[vspd]")

    # Step 2: 9:16 Transformative Layout -> 1080x1920 [vbase]
    if layout == "zoom":
        vf_parts.append(
            f"[vspd]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,{grade_flt}{mirror_flt},setsar=1[vbase]"
        )
    elif layout == "top":
        vf_parts.append(
            f"[vspd]split=2[bg0][fg0];"
            f"[bg0]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=26:4,eq=brightness=-0.22[bg];"
            f"[fg0]scale=1080:1120:force_original_aspect_ratio=increase,crop=1080:1120,{grade_flt}{mirror_flt}[fg];"
            f"[bg][fg]overlay=0:420,setsar=1[vbase]"
        )
    elif layout == "podcast":
        # Dual-crop split screen (top half left-weighted, bottom half right-weighted) for 2-speaker clips!
        vf_parts.append(
            f"[vspd]{grade_flt}{mirror_flt},split=2[top0][bot0];"
            f"[top0]scale=1440:960:force_original_aspect_ratio=increase,crop=1080:960:80:0[topv];"
            f"[bot0]scale=1440:960:force_original_aspect_ratio=increase,crop=1080:960:280:0[botv];"
            f"[topv][botv]vstack=inputs=2,setsar=1[vbase]"
        )
    else:
        # Default 'blur' — Blurred 9:16 backdrop + crisp 16:9 / 4:3 foreground
        vf_parts.append(
            f"[vspd]split=2[bg0][fg0];"
            f"[bg0]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=24:4,eq=brightness=-0.16[bg];"
            f"[fg0]scale=1080:-2,{grade_flt}{mirror_flt}[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[vbase]"
        )

    cur_v = "vbase"
    step_no = 0

    # Step 3: Overlay crisp RGBA Hook Title Box + Watermark PNG
    if banner_idx is not None:
        step_no += 1
        nxt = f"vov{step_no}"
        vf_parts.append(f"[{cur_v}][{banner_idx}:v]overlay=0:0:format=auto[{nxt}]")
        cur_v = nxt

    # Step 4: Overlay timed RGBA Subtitle Sprites (adjusted by speed so lip-sync stays 100% exact!)
    for s_item in sub_inputs:
        step_no += 1
        nxt = f"vsub{step_no}"
        st = max(0.0, float(s_item["start"]) / speed)
        en = max(st + 0.15, float(s_item["end"]) / speed)
        y_pos = int(s_item["y"])
        vf_parts.append(
            f"[{cur_v}][{s_item['idx']}:v]overlay=0:{y_pos}:enable='between(t,{st:.2f},{en:.2f})':format=auto[{nxt}]"
        )
        cur_v = nxt

    # Step 5: Smooth 60fps Retention Progress Bar at very bottom (y = H - 10)
    if prog_bar:
        step_no += 1
        nxt = f"vbar{step_no}"
        vf_parts.append(
            f"color=c=#ff2442@0.95:s=1080x10:r=30:d={out_dur:.2f}[pbar];"
            f"[{cur_v}][pbar]overlay=x='-W+W*(t/{out_dur:.2f})':y=H-10:shortest=1[{nxt}]"
        )
        cur_v = nxt

    vf_parts.append(f"[{cur_v}]format=yuv420p[vout]")
    filter_complex = ";".join(vf_parts)

    # Audio chain: speed + optional subtle 2% pitch shift to defeat automated audio fingerprinting
    af_chain = []
    if pitch_shift:
        af_chain.append("asetrate=44100*1.02,aresample=44100")
    af_chain.append(f"atempo={speed:.4f}")
    af_str = ",".join(af_chain)

    cmd.extend(["-filter_complex", filter_complex, "-map", "[vout]", "-map", "0:a?"])
    cmd.extend(["-af", af_str])

    if encoder == "h264_videotoolbox":
        cmd.extend(["-c:v", "h264_videotoolbox", "-b:v", "6500k", "-allow_sw", "1"])
    else:
        cmd.extend(["-c:v", "libx264", "-preset", "fast", "-crf", "20"])

    cmd.extend(["-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out_mp4)])
    return cmd


def probe_has_audio(ffprobe_bin, src_mp4):
    if not ffprobe_bin:
        return True
    try:
        r = subprocess.run(
            [ffprobe_bin, "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0", str(src_mp4)],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return bool(r.stdout.strip())
    except Exception:
        return True


def run_render_batch_worker(jid, payload):
    ffmpeg = find_bin("ffmpeg")
    ffprobe = find_bin("ffprobe")
    ytdlp = find_bin("yt-dlp")
    if not ffmpeg:
        update_job(jid, status="error", error="Không tìm thấy FFmpeg trên máy tính.")
        return

    url = str(payload.get("url") or "").strip()
    local_source_override = str(payload.get("localSourcePath") or "").strip()
    vid_id = clean_video_id(payload.get("videoId") or url or "local")
    clips = payload.get("clips") or []
    settings = payload.get("settings") or {}

    if not clips:
        update_job(jid, status="error", error="Danh sách clip cần xuất đang trống.")
        return

    # 1. Resolve or download source MP4
    if local_source_override and Path(local_source_override).exists():
        src_mp4 = Path(local_source_override)
    else:
        src_mp4 = SOURCE_DIR / f"{vid_id}.mp4"
        if not src_mp4.exists() or src_mp4.stat().st_size < 100_000:
            if not url or not ytdlp:
                update_job(
                    jid,
                    status="error",
                    error="Chưa có video gốc trong bộ đệm và thiếu URL YouTube hoặc yt-dlp để tải tự động.",
                )
                return
            update_job(jid, progress=6, message="Đang tự động tải video gốc 1080p bằng yt-dlp trước khi cắt...")
            dl_sub = create_job("download_sub", vid_id)
            run_download_source_worker(dl_sub["id"], url, vid_id, 1080)
            if JOBS[dl_sub["id"]]["status"] != "done" or not src_mp4.exists():
                update_job(jid, status="error", error=JOBS[dl_sub["id"]].get("error") or "Không tải được video gốc.")
                return

    has_audio = probe_has_audio(ffprobe, src_mp4)
    job_tmp = Path(tempfile.mkdtemp(prefix=f"v12_{jid}_", dir=str(TEMP_DIR)))
    outputs = []

    try:
        total = len(clips)
        workers = min(total, max(1, int(CAPS.get("parallelWorkers", 2))))
        done_count = 0
        done_lock = threading.Lock()

        def render_one_clip(idx, clip):
            nonlocal done_count
            c_title = str(clip.get("title") or f"Clip_{idx:02d}")
            st = max(0.0, float(clip.get("start", 0)))
            en = max(st + 5.0, float(clip.get("end", st + 65)))
            dur = en - st
            slug = safe_slug(c_title)
            stamp = time.strftime("%H%M%S")
            base_name = f"{vid_id}_{idx:02d}_{int(st)}s-{int(en)}s_{slug}_{stamp}"
            out_mp4 = RENDER_DIR / f"{base_name}.mp4"
            out_srt = RENDER_DIR / f"{base_name}.srt"

            overlay_png_path = None
            ov_b64 = str(clip.get("overlayPngBase64") or "")
            if ov_b64:
                if "," in ov_b64:
                    ov_b64 = ov_b64.split(",", 1)[1]
                overlay_png_path = job_tmp / f"ov_{idx}.png"
                overlay_png_path.write_bytes(base64.b64decode(ov_b64))

            sub_png_items = []
            raw_sprites = clip.get("subSprites") or []
            for s_i, sp in enumerate(raw_sprites[:60]):
                sb64 = str(sp.get("pngBase64") or "")
                if not sb64:
                    continue
                if "," in sb64:
                    sb64 = sb64.split(",", 1)[1]
                sp_path = job_tmp / f"sub_{idx}_{s_i}.png"
                sp_path.write_bytes(base64.b64decode(sb64))
                sub_png_items.append({
                    "path": sp_path,
                    "start": float(sp.get("start", 0)),
                    "end": float(sp.get("end", 2)),
                    "y": int(sp.get("y", 1300)),
                })

            srt_text = str(clip.get("srtText") or "").strip()
            if srt_text:
                out_srt.write_text(srt_text + "\n", encoding="utf-8")

            encoders_to_try = [CAPS["hwAccel"]] if CAPS["hwAccel"] == "libx264" else [CAPS["hwAccel"], "libx264"]
            rendered_ok = False
            last_err = ""

            for enc_name in encoders_to_try:
                cmd = build_ffmpeg_916_cmd(
                    ffmpeg,
                    src_mp4,
                    out_mp4,
                    st,
                    dur,
                    settings,
                    overlay_png_path,
                    sub_png_items,
                    encoder=enc_name,
                )
                if not has_audio:
                    clean_cmd = []
                    skip_next = False
                    for token in cmd:
                        if skip_next:
                            skip_next = False
                            continue
                        if token in ("-af", "-c:a", "-b:a") or token == "0:a?":
                            if token == "0:a?":
                                clean_cmd.pop()
                            else:
                                skip_next = True
                            continue
                        clean_cmd.append(token)
                    cmd = clean_cmd

                proc = subprocess.run(cmd, capture_output=True, text=True)
                if proc.returncode == 0 and out_mp4.exists() and out_mp4.stat().st_size > 10_000:
                    rendered_ok = True
                    break
                last_err = (proc.stderr or "")[-450:]

            if not rendered_ok:
                raise RuntimeError(f"FFmpeg lỗi ở clip #{idx}: {last_err}")

            with done_lock:
                done_count += 1
                pct = int(14 + (done_count / total) * 84)
                update_job(
                    jid,
                    progress=pct,
                    message=f"⚡ M4 Parallel ({workers} luồng): Xong {done_count}/{total} clip (\"{c_title[:28]}\")",
                )

            return {
                "index": idx,
                "title": c_title,
                "fileName": out_mp4.name,
                "path": str(out_mp4),
                "srtPath": str(out_srt) if out_srt.exists() else "",
                "sizeMB": round(out_mp4.stat().st_size / (1024 * 1024), 2),
                "downloadUrl": f"http://127.0.0.1:{PORT}/api/media/render/{urllib.parse.quote(out_mp4.name)}",
            }

        update_job(jid, progress=14, message=f"⚡ Đang chạy {workers} luồng phần cứng ({CAPS['hwAccel']}) song song cho {total} clip...")
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(render_one_clip, idx, clip) for idx, clip in enumerate(clips, start=1)]
            for f in as_completed(futs):
                outputs.append(f.result())

        outputs.sort(key=lambda x: x["index"])

        update_job(
            jid,
            status="done",
            progress=100,
            outputs=outputs,
            message=f"✅ Đã xuất thành công {len(outputs)} clip MP4 9:16 chuẩn TikTok tại {RENDER_DIR.name}!",
        )
    except Exception as e:
        update_job(jid, status="error", error=str(e))
    finally:
        shutil.rmtree(job_tmp, ignore_errors=True)


class BridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # Quiet clean single-line logs
        sys.stdout.write(f"[Bridge V12] {self.command} {self.path} -> {args[1] if len(args) > 1 else ''}\n")

    def _send_cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Range, Authorization")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Expose-Headers", "Content-Length, Content-Range, Accept-Ranges")

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self._send_cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_file(self, file_path: Path, download=False):
        if not file_path.exists() or not file_path.is_file():
            return self._json({"ok": False, "error": "File not found"}, 404)

        size = file_path.stat().st_size
        ctype, _ = mimetypes.guess_type(str(file_path))
        ctype = ctype or "application/octet-stream"
        range_hdr = self.headers.get("Range")

        if range_hdr and range_hdr.startswith("bytes="):
            m = re.match(r"bytes=(\d*)-(\d*)", range_hdr)
            if m:
                start = int(m.group(1)) if m.group(1) else 0
                end = int(m.group(2)) if m.group(2) else size - 1
                start = max(0, min(start, size - 1))
                end = max(start, min(end, size - 1))
                length = end - start + 1
                self.send_response(206)
                self._send_cors()
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(length))
                self.end_headers()
                with file_path.open("rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(65536, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                return

        self.send_response(200)
        self._send_cors()
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(size))
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{file_path.name}"')
        self.end_headers()
        with file_path.open("rb") as f:
            shutil.copyfileobj(f, self.wfile)

    def do_OPTIONS(self):
        self.send_response(204)
        self._send_cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        p = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if p in ("/", "/index.html"):
            return self._serve_file(BASE_DIR / "index.html")

        if p == "/api/health":
            with JOBS_LOCK:
                recent_jobs = sorted(JOBS.values(), key=lambda x: x["createdAt"], reverse=True)[:8]
            return self._json({
                "ok": True,
                "version": "V12.0-Hybrid",
                "port": PORT,
                "tools": CAPS,
                "jobs": recent_jobs,
            })

        if p == "/api/job":
            jid = (qs.get("id") or [""])[0]
            with JOBS_LOCK:
                job = JOBS.get(jid)
            if not job:
                return self._json({"ok": False, "error": "Không tìm thấy tiến trình"}, 404)
            return self._json({"ok": True, "job": job})

        if p.startswith("/api/media/source/"):
            fname = Path(urllib.parse.unquote(p.replace("/api/media/source/", "", 1))).name
            return self._serve_file(SOURCE_DIR / fname)

        if p.startswith("/api/media/render/"):
            fname = Path(urllib.parse.unquote(p.replace("/api/media/render/", "", 1))).name
            dl = (qs.get("dl") or ["0"])[0] == "1"
            return self._serve_file(RENDER_DIR / fname, download=dl)

        return self._json({"ok": False, "error": "Not found"}, 404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        p = parsed.path
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            payload = {}

        if p == "/api/inspect":
            return self._handle_inspect(payload)

        if p == "/api/download_source":
            url = str(payload.get("url") or "").strip()
            if not url:
                return self._json({"ok": False, "error": "Thiếu URL video YouTube"}, 400)
            vid_id = clean_video_id(payload.get("videoId") or url)
            max_h = int(payload.get("maxHeight") or 1080)
            job = create_job("download", f"Tải mồi {vid_id}")
            threading.Thread(
                target=run_download_source_worker, args=(job["id"], url, vid_id, max_h), daemon=True
            ).start()
            return self._json({"ok": True, "jobId": job["id"], "videoId": vid_id})

        if p == "/api/render_batch":
            job = create_job("render", f"Render {len(payload.get('clips') or [])} clip 9:16")
            threading.Thread(target=run_render_batch_worker, args=(job["id"], payload), daemon=True).start()
            return self._json({"ok": True, "jobId": job["id"]})

        if p == "/api/open_folder":
            folder_kind = payload.get("folder")
            which_dir = SOURCE_DIR if folder_kind == "source" else (PLAYLIST_DIR if folder_kind == "playlist" else RENDER_DIR)
            try:
                sys_name = platform.system()
                if sys_name == "Darwin":
                    subprocess.Popen(["open", str(which_dir)])
                elif sys_name == "Windows":
                    subprocess.Popen(["explorer", str(which_dir)])
                else:
                    subprocess.Popen(["xdg-open", str(which_dir)])
                return self._json({"ok": True, "dir": str(which_dir)})
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 500)

        if p == "/api/download_playlist":
            pl_id = str(payload.get("playlistId") or "").strip()
            pl_title = safe_slug(payload.get("title") or pl_id or "playlist", 48)
            urls = payload.get("urls") or []
            if not pl_id and not urls:
                return self._json({"ok": False, "error": "Thiếu ID Playlist hoặc danh sách video"}, 400)
            job = create_job("playlist", f"Tải trọn bộ Playlist: {pl_title}")
            threading.Thread(
                target=run_download_playlist_worker, args=(job["id"], pl_id, pl_title, urls), daemon=True
            ).start()
            return self._json({"ok": True, "jobId": job["id"], "folder": str(PLAYLIST_DIR / pl_title)})

        return self._json({"ok": False, "error": "Unknown API route"}, 404)

    def _handle_inspect(self, payload):
        ytdlp = find_bin("yt-dlp")
        if not ytdlp:
            return self._json({"ok": False, "error": "Chưa cài yt-dlp trên máy tính."}, 500)

        url = str(payload.get("url") or "").strip()
        if not url:
            return self._json({"ok": False, "error": "Thiếu URL YouTube."}, 400)

        vid_id = clean_video_id(payload.get("videoId") or url)
        pref_langs = str(payload.get("subLangs") or "en.*,en,vi.*,vi,es,pt,fr,de,ja,ko").strip()
        sub_tmp = Path(tempfile.mkdtemp(prefix=f"sub_{vid_id}_", dir=str(TEMP_DIR)))

        try:
            # 1. Fetch rich metadata + YouTube Most Replayed heatmap + chapters
            meta_proc = subprocess.run(
                [ytdlp, "--dump-single-json", "--no-playlist", "--skip-download", url],
                capture_output=True,
                text=True,
                timeout=35,
            )
            if meta_proc.returncode != 0:
                err_msg = (meta_proc.stderr or meta_proc.stdout or "yt-dlp failed")[-300:]
                return self._json({"ok": False, "error": err_msg}, 500)

            info = json.loads(meta_proc.stdout)
            duration = int(info.get("duration") or 0)
            heatmap = info.get("heatmap") or []
            chapters = info.get("chapters") or []
            peaks = extract_golden_peaks(heatmap, duration, 68)

            # 2. Fetch auto/manual VTT subtitles cleanly into sub_tmp
            cues = []
            sub_proc = subprocess.run(
                [
                    ytdlp,
                    "--no-playlist",
                    "--skip-download",
                    "--write-subs",
                    "--write-auto-subs",
                    "--sub-langs",
                    pref_langs,
                    "--sub-format",
                    "vtt/srt/best",
                    "-o",
                    str(sub_tmp / "%(id)s.%(ext)s"),
                    url,
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            sub_files = sorted(list(sub_tmp.glob("*.vtt")) + list(sub_tmp.glob("*.srt")))
            chosen_lang = ""
            if sub_files:
                # Prefer English or Vietnamese or manual subtitle first
                sub_files.sort(key=lambda p: (0 if ".en" in p.name else (1 if ".vi" in p.name else 2), len(p.name)))
                chosen_lang = sub_files[0].name
                cues = parse_vtt_or_srt(sub_files[0].read_text(encoding="utf-8", errors="ignore"))

            cached_mp4 = SOURCE_DIR / f"{vid_id}.mp4"
            already_cached = cached_mp4.exists() and cached_mp4.stat().st_size > 200_000

            return self._json({
                "ok": True,
                "videoId": vid_id,
                "title": info.get("title") or "",
                "duration": duration,
                "uploader": info.get("uploader") or info.get("channel") or "",
                "channelId": info.get("channel_id") or "",
                "viewCount": info.get("view_count") or 0,
                "heatmap": heatmap,
                "goldenPeaks": peaks,
                "chapters": chapters,
                "subtitles": cues,
                "subFileUsed": chosen_lang,
                "sourceCached": already_cached,
                "streamUrl": f"http://127.0.0.1:{PORT}/api/media/source/{vid_id}.mp4" if already_cached else "",
            })
        except Exception as e:
            return self._json({"ok": False, "error": str(e)}, 500)
        finally:
            shutil.rmtree(sub_tmp, ignore_errors=True)


def main():
    print("=" * 68)
    print("🚀 YOUTUBE REUP PRO V12 — LOCAL AUTOMATION BRIDGE")
    print(f"🌐 Web UI & API : http://127.0.0.1:{PORT}/")
    print(f"🎬 yt-dlp       : {'✅ Sẵn sàng (' + CAPS['ytdlpPath'] + ')' if CAPS['ytdlp'] else '❌ Chưa cài'}")
    print(f"⚡ FFmpeg       : {'✅ Sẵn sàng (' + CAPS['hwAccel'] + ')' if CAPS['ffmpeg'] else '❌ Chưa cài'}")
    print(f"📂 Thư mục MP4  : {RENDER_DIR}")
    print("=" * 68)

    server = ThreadingHTTPServer(("127.0.0.1", PORT), BridgeHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n⏹ Đã dừng Trạm Tự Động ReUp Bridge V12.")
        server.server_close()


if __name__ == "__main__":
    main()
