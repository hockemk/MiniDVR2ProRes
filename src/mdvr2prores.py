#!/usr/bin/env python3
"""
MiniDVR -> ProRes / MP4  V1.3.5
Converts Mini DVR captures made with the open-minidvr-50i / GR8DVR firmware (one video FIELD per
AVI frame, NTSC) into files for DaVinci Resolve, keeping every field:
  mp4       H.264 960x720 59.94p 4:3  (default; plays in Windows, edits smoothly)
  edit60sq  ProRes 422 HQ 960x720 59.94p square pixels
  archive   ProRes 422 HQ interlaced 29.97i (all fields kept)
The picture is trimmed a few pixels all around (4:3 kept) to hide the dark top line.

  python mdvr2prores.py                      -> GUI
  python mdvr2prores.py clip.AVI [--preset mp4|edit60sq|archive] [--field auto|tff|bff] [--trim 4]
                                            [--no-destripe] [--destripe-strength 1.0]
                                            -> command line
"""
import argparse, json, os, queue, re, shutil, struct, subprocess, sys, tempfile, threading
from pathlib import Path

__version__ = "1.3.5"

NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CFG_PATH = Path.home() / ".mdvr2prores.json"

PRESETS = {
    "mp4":      "MP4 (H.264) 960×720 59.94p 4:3  ← 編集・確認用(推奨)",
    "edit60sq": "ProRes 960×720 59.94p 正方画素 4:3",
    "archive":  "ProRes アーカイブ インターレース 29.97i(全フィールド保存・元データ用)",
}
DEFAULT_PRESET = "mp4"
DEFAULT_TRIM = 4            # frame rows trimmed at the top and at the bottom (the left/right trim follows)
DEFAULT_CRF = 18
PROFILES = {"422 HQ": 3, "422": 2}
NTSC_FIELD = "60000/1001"
SLOT_US_NTSC = 1001e6 / 60000          # one NTSC field = 16683.33 microseconds


# ------------------------------------------------------------------ ffmpeg
def app_dirs():
    d = []
    if getattr(sys, "_MEIPASS", None):
        d.append(Path(sys._MEIPASS))
    d.append(Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent)
    return d


def ffmpeg_ok(path):
    try:
        r = subprocess.run([str(path), "-version"], capture_output=True, text=True, errors="replace",
                           timeout=20, creationflags=NOWIN)
        return r.returncode == 0 and "ffmpeg" in (r.stdout + r.stderr).lower()
    except Exception:
        return False


def find_ffmpeg(configured=None):
    cands = [configured] + [str(d / n) for d in app_dirs() for n in ("ffmpeg.exe", "ffmpeg")] + [shutil.which("ffmpeg")]
    for c in cands:
        if c and Path(c).is_file() and ffmpeg_ok(c):
            return c
    return None


def probe_duration(ffmpeg, src):
    r = subprocess.run([ffmpeg, "-hide_banner", "-i", str(src)], capture_output=True, text=True,
                       errors="replace", creationflags=NOWIN)
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else 0.0


def real_duration(ffmpeg, src):
    """True length in seconds. The AVI header duration is unreliable, so measure the audio."""
    r = subprocess.run([ffmpeg, "-hide_banner", "-i", str(src), "-vn", "-f", "null", "-"],
                       capture_output=True, text=True, errors="replace", creationflags=NOWIN)
    ts = re.findall(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr.replace("\r", "\n"))
    if ts:
        h, m, sec = ts[-1]
        return int(h) * 3600 + int(m) * 60 + float(sec)
    return probe_duration(ffmpeg, src)


# ------------------------------------------------------------------ timing
def avi_slot_us(path):
    """Microseconds per AVI frame slot, read from the video stream header (scale/rate).
    The Mini DVR writes a wrong rate (~15 fps) there, but frame numbers still count field slots,
    so this is the unit needed to turn frame timestamps back into slot numbers."""
    try:
        with open(path, "rb") as f:
            d = f.read(32768)
        i = d.find(b"strh")
        while i >= 0:
            if d[i + 8:i + 12] == b"vids":
                scale, rate = struct.unpack_from("<II", d, i + 8 + 20)
                if scale and rate:
                    return scale * 1e6 / rate
            i = d.find(b"strh", i + 4)
    except Exception:
        pass
    return None


def _avi_idx1(f, file_size):
    """(offset, size) of the idx1 chunk data, found by walking the top-level RIFF chunks
    (seeking over the movie data, never reading it). Falls back to searching the tail of
    the file for non-standard layouts. Returns None when there is no idx1."""
    try:
        f.seek(0)
        head = f.read(12)
        if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
            pos = 12
            while pos + 8 <= file_size:
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                size = struct.unpack_from("<I", hdr, 4)[0]
                if hdr[:4] == b"idx1":
                    return pos + 8, min(size, file_size - pos - 8)
                if size > file_size:            # corrupt chunk size: stop walking
                    break
                pos += 8 + size + (size & 1)    # chunks are word-aligned
    except Exception:
        pass
    # Fallback: idx1 sits at the end of the file (a few MB even for hours of fields),
    # so searching the tail is enough and keeps memory bounded on long captures.
    tail = min(file_size, 32 * 1024 * 1024)
    try:
        f.seek(file_size - tail)
        d = f.read(tail)
    except Exception:
        return None
    i = d.rfind(b"idx1")
    if i < 0 or i + 8 > len(d):
        return None
    size = struct.unpack_from("<I", d, i + 4)[0]
    return file_size - tail + i + 8, min(size, len(d) - i - 8)


def avi_stalls(path):
    """[(after_field_count, insert_fields)] for places where the video stalled while audio kept
    recording. The AVI timestamps do not show such a stall (fields simply resume), so without
    repair everything after it is out of sync by the stall length. The idx1 interleave does show
    it: audio chunks keep arriving with almost no video fields between them (measured on a real
    capture: 6 audio chunks / 3.17 s at one point, after which sync was off by that much; normal
    chunks run at most ~0.04 s ahead of the fields, so a chunk running >0.12 s ahead is a stall).
    insert_fields is even, so top/bottom parity is preserved when the gap is filled by repeating
    the last field. Only the header and the idx1 chunk are read, so multi-GB captures are fine.
    Returns [] when there is no idx1 or no stall."""
    try:
        file_size = Path(path).stat().st_size
        with open(path, "rb") as f:
            head = f.read(min(file_size, 262144))
            # audio byte rate from the auds stream format (WAVEFORMATEX: rate, byte rate, ...)
            byte_rate = None
            i = head.find(b"auds")
            if i >= 0:
                j = head.find(b"strf", i)
                if j >= 0 and j + 24 <= len(head):
                    byte_rate = struct.unpack_from("<I", head, j + 8 + 8)[0] or None
            found = _avi_idx1(f, file_size) if byte_rate else None
            if not found:
                return []
            offset, size = found
            f.seek(offset)
            d = f.read(size)
    except Exception:
        return []
    field_sec = SLOT_US_NTSC / 1e6
    stalls, vcount, prev_v, prev_a, cur = [], 0, 0, 0.0, None
    for p in range(0, len(d) - 15, 16):
        cid, _flags, _off, sz = d[p:p + 4], *struct.unpack_from("<III", d, p + 4)
        if cid[:2] == b"00":
            vcount += 1
        elif cid[:2] == b"01":
            a_sec = prev_a + sz / byte_rate
            excess = (a_sec - prev_a) - (vcount - prev_v) * field_sec
            if excess > 0.12:                      # audio ran well ahead of the fields
                if cur is None:
                    cur = [vcount, 0.0]
                cur[1] += excess
            elif cur is not None:
                stalls.append(cur)
                cur = None
            prev_v, prev_a = vcount, a_sec
    if cur is not None:
        stalls.append(cur)
    out = []
    for after, excess in stalls:
        n = int(round(excess / field_sec / 2)) * 2
        # >=12 fields (0.2 s): shorter excesses are interleave jitter, longer ones are
        # audible lip-sync error. A "stall" after the last field is just trailing audio.
        if n >= 12 and after < vcount:
            out.append((after, n))
    return out


def timing_filters(slot_us, stalls=()):
    """Put every field on the true NTSC 59.94 Hz grid, in a 1-microsecond timebase.
    (The AVI timebase is ~65 ms; computing new timestamps in it rounds them and duplicates fields.)
    Fields the firmware dropped are filled with a copy of the previous one, so that the
    top/bottom alternation stays correct for the whole clip. A video stall (see avi_stalls) is
    repaired the same way: fields after it are shifted later by the stall length and the fps
    filter fills the gap with copies of the last field before the stall (a freeze), which puts
    picture and sound back in sync."""
    if slot_us:
        c = SLOT_US_NTSC / slot_us
        shift = "".join(rf"+if(gte(PTS/{slot_us:.3f}\,{after})\,{n * SLOT_US_NTSC:.1f}\,0)"
                        for after, n in stalls)
        return ["settb=1/1000000", f"setpts=PTS*{c:.12f}{shift}", f"fps={NTSC_FIELD}:round=near"]
    return ["settb=1/1000000", f"setpts=N*{SLOT_US_NTSC:.6f}"]        # header unreadable: no gap info


def detect_field_order(ffmpeg, src, slot_us, start=10, count=90, stalls=()):
    """Find which parity the even field slots have, from the picture itself.
    A bottom field is sampled half a line below the top field. For two consecutive fields of the
    same scene we test both 'second field is half a line lower' and 'half a line higher'.
    Returns (field, note) with field 'tff' (even slots are top) or 'bff'."""
    W, H = 88, 240
    vf = ",".join(timing_filters(slot_us, stalls) + [f"select=between(n\\,{start}\\,{start + count - 1})",
                                             f"scale={W}:{H}:flags=area", "format=gray"])
    try:
        r = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(src), "-an", "-vf", vf,
                            "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                           capture_output=True, creationflags=NOWIN, timeout=180)
    except Exception as e:
        return "tff", f"判定できませんでした(tff を使用): {e}"
    data, fs = r.stdout, W * H
    n = len(data) // fs
    if n < 12:
        return "tff", "短すぎて判定できませんでした(tff を使用)"
    votes_a = votes_b = 0
    for k in range(0, n - 1, 2):
        a, b = data[k * fs:(k + 1) * fs], data[(k + 1) * fs:(k + 2) * fs]
        sa = sb = 0.0
        for y in range(8, H - 9):
            r0, r1, r2 = a[(y - 1) * W:y * W], a[y * W:(y + 1) * W], a[(y + 1) * W:(y + 2) * W]
            q = b[y * W:(y + 1) * W]
            for p0, p1, p2, v in zip(r0, r1, r2, q):
                ea = (p1 + p2) * 0.5 - v        # second field half a line BELOW the first
                eb = (p0 + p1) * 0.5 - v        # second field half a line ABOVE the first
                sa += ea * ea
                sb += eb * eb
        if sa < sb:
            votes_a += 1
        elif sb < sa:
            votes_b += 1
    tot = votes_a + votes_b
    if tot == 0:
        return "tff", "判定できませんでした(tff を使用)"
    frac = votes_a / tot
    if frac >= 0.6:
        return "tff", f"フィールド順を自動判定: tff ({votes_a}/{tot}組で一致)"
    if frac <= 0.4:
        return "bff", f"フィールド順を自動判定: bff ({votes_b}/{tot}組で一致)"
    return "tff", f"フィールド順が判定できませんでした(tff を使用。{votes_a}対{votes_b})"


# ------------------------------------------------------------------ commands
def trim_px(trim):
    """(rows trimmed at top and at bottom of the 480-line frame, columns trimmed left and right).
    The columns follow the rows so the picture stays 4:3 (704x480 with 10:11 pixels)."""
    v = max(0, int(trim)) // 2 * 2
    h = 2 * round(v * 704 / 480 / 2)
    return v, h


# ------------------------------------------------------------------ destripe
# Diagonal stripe noise measured on real Mini DVR captures (two clips, same rig):
#   * a herringbone interference tone at fx=0.0948 cycles/pixel (~66.8 cycles/line,
#     period ~10.5 px), spread over fy=+/-0.22 because the source is not locked to
#     horizontal sync (its phase drifts field to field), amplitude ~3-5 luma levels;
#   * NTSC colour-subcarrier leakage into luma at fx=0.2656 (187 cycles/line,
#     period ~3.8 px), fy=0, amplitude ~1 level.
# Both live in luma only, so the notch is applied to Y only, per field, BEFORE
# weaving/scaling (afterwards the stripes moire and spread across frequencies).
# ffmpeg's fftfilt does the FFT, so no extra dependency is needed. In fftfilt
# expressions X/Y are coordinates in the (padded, complex-interleaved) FFT array,
# so the normalised frequency is min(X, 2*WS-X)/(2*WS) -- verified empirically
# against numpy FFT measurements on the real captures.
# (fx, fy, sigma_x, sigma_y) in cycles/pixel. The diagonal interference spreads
# over fy ~ 0.12-0.36, so cover it with several narrow notches instead of one
# long one: a single sigma_y=0.25 notch also cut ~half the energy at fy=0,
# which is where vertical edges live, and their contours rang horizontally
# (step-edge ripple max 4.4 levels -> 1.0, stripe residual 0.39/0.89 ->
# 0.57/1.09 on the two samples, from 3.4/5.2 untreated). The subcarrier is a
# single coherent tone, so its notch can be much narrower in fx (0.003),
# which likewise cuts its edge ringing without leaving more of it behind.
DESTRIPE_NOTCHES = (
    (0.0948, 0.12, 0.008, 0.06),    # diagonal interference, fy spread covered
    (0.0948, 0.18, 0.008, 0.06),    # by five narrow notches
    (0.0948, 0.24, 0.008, 0.06),
    (0.0948, 0.30, 0.008, 0.06),
    (0.0948, 0.36, 0.008, 0.06),
    (0.2656, 0.00, 0.002, 0.03),    # colour subcarrier leakage (narrow in fx)
)
DEFAULT_DESTRIPE = 1.0        # strength 0..1 (0 = off)


def destripe_filter(strength=DEFAULT_DESTRIPE):
    """Filter graph that notches the stripe frequencies out of luma, or None
    when strength is 0.

    The notch correction is attenuated near strong edges (Sobel mask, blurred):
    ringing lives next to high-contrast contours, while the stripes are just as
    visible in flat areas, so blending the original back in near edges trades a
    little stripe residue there for much cleaner contours. Chroma is untouched
    either way (weight_U=weight_V=1, and the mask merge blends identical chroma).
    """
    if not strength:
        return None
    fx = "min(X,2*WS-X)/(2*WS)"
    fy = "min(Y,2*HS-Y)/(2*HS)"
    weight = "*".join(
        f"(1-{strength:g}*exp(-pow(({fx}-{cx})/{sx},2))*exp(-pow(({fy}-{cy})/{sy},2)))"
        for cx, cy, sx, sy in DESTRIPE_NOTCHES)
    notch = f"fftfilt=weight_Y='{weight}':weight_U=1:weight_V=1"
    return (f"split=3[ds_orig][ds_in][ds_mask_in];[ds_in]{notch}[ds_out];"
            "[ds_mask_in]format=gray,sobel=planes=1,gblur=sigma=5,"
            "lut=y='clip(val*0.5,0,255)',format=yuv420p[ds_mask];"
            "[ds_out][ds_orig][ds_mask]maskedmerge")


def build_vf(preset, field="tff", fix_rate=True, slot_us=None, trim=DEFAULT_TRIM,
             destripe=DEFAULT_DESTRIPE, stalls=()):
    """Each AVI frame is ONE field (704x240); two consecutive fields make one frame."""
    ch = []
    if fix_rate:
        ch += timing_filters(slot_us, stalls)
    # JPEG is full range 4:2:0 per field. Convert to 10-bit 4:2:2 limited range BEFORE weaving,
    # so each field's chroma is upsampled within its own field (no chroma bleed between fields).
    ds = destripe_filter(destripe)
    if ds:
        ch.append(ds)          # per field, before weaving: stripes are still narrowband here
    ch.append("scale=out_range=tv:flags=accurate_rnd+full_chroma_int")
    ch.append("format=yuv422p10le")
    v, h = trim_px(trim)
    if v or h:
        # Trim the same amount from the top and bottom of BOTH fields, so top/bottom parity is kept.
        # (The first line of every field is dark in Mini DVR captures; the right edge is dim.)
        ch.append(f"crop={704 - 2 * h}:{240 - v}:{h}:{v // 2}")
    ch.append("weave=first_field=" + ("top" if field == "tff" else "bottom"))
    ch.append("setfield=" + ("tff" if field == "tff" else "bff"))     # flag the frame as interlaced
    ch.append("setsar=10/11")                                          # shown as 4:3
    if preset != "archive":
        ch.append(f"bwdif=mode=send_field:parity={field}:deint=all")
        ch.append("scale=960:720:flags=lanczos+accurate_rnd+full_chroma_int")
        ch.append("setsar=1")
    ch.append("format=yuv422p10le")
    return ",".join(ch)


COLOR_TAGS = ["-colorspace", "smpte170m", "-color_primaries", "smpte170m",
              "-color_trc", "smpte170m", "-color_range", "tv"]


def build_cmd(ffmpeg, src, dst, preset="archive", field="tff", fix_rate=True, profile=3,
              audio=True, slot_us=None, progress=True, trim=DEFAULT_TRIM,
              destripe=DEFAULT_DESTRIPE, stalls=()):
    """ProRes (.mov) for DaVinci Resolve."""
    cmd = [ffmpeg, "-hide_banner", "-y", "-loglevel", "error"]
    if progress:
        cmd += ["-progress", "pipe:1", "-nostats"]
    cmd += ["-i", str(src), "-vf", build_vf(preset, field, fix_rate, slot_us, trim, destripe, stalls)]
    if fix_rate:
        cmd += ["-r", "30000/1001" if preset == "archive" else NTSC_FIELD]
    if preset == "archive":
        # interlaced ProRes; the container's 'fiel' flag must say the same as the picture data
        cmd += ["-flags", "+ildct+ilme", "-field_order", "tt" if field == "tff" else "bb"]
    cmd += ["-c:v", "prores_ks", "-profile:v", str(profile), "-vendor", "apl0",
            "-pix_fmt", "yuv422p10le", "-movflags", "+write_colr"] + COLOR_TAGS
    if audio:
        cmd += ["-af", "aresample=48000", "-c:a", "pcm_s16le", "-ar", "48000"]
    else:
        cmd += ["-an"]
    return cmd + [str(dst)]


def build_mp4_cmd(ffmpeg, src, dst, field="tff", fix_rate=True, slot_us=None, seconds=0,
                  audio=True, progress=True, trim=DEFAULT_TRIM, crf=DEFAULT_CRF,
                  destripe=DEFAULT_DESTRIPE, stalls=()):
    """H.264 MP4, 960x720, 59.94p, 4:3. Windows plays it and makes thumbnails; Resolve edits it smoothly."""
    cmd = [ffmpeg, "-hide_banner", "-y", "-loglevel", "error"]
    if progress:
        cmd += ["-progress", "pipe:1", "-nostats"]
    cmd += ["-i", str(src)]
    if seconds:
        cmd += ["-t", str(seconds)]
    cmd += ["-vf", build_vf("mp4", field, fix_rate, slot_us, trim, destripe, stalls) + ",scale=out_range=tv,format=yuv420p"]
    if fix_rate:
        cmd += ["-r", NTSC_FIELD]
    cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", str(crf), "-profile:v", "high", "-level", "4.1",
            "-g", "30", "-pix_fmt", "yuv420p"] + COLOR_TAGS
    cmd += ["-c:a", "aac", "-b:a", "192k", "-ar", "48000"] if audio else ["-an"]
    return cmd + ["-movflags", "+faststart", str(dst)]


def out_name(src, preset, out_dir=None):
    src = Path(src)
    d = Path(out_dir) if out_dir else src.parent
    return d / (f"{src.stem}_h264.mp4" if preset == "mp4" else f"{src.stem}_{preset}_prores.mov")


def mp4_name(src, out_dir=None):
    return out_name(src, "mp4", out_dir)


def planned_outputs(src, o):
    """[(kind, path)] that converting `src` with options `o` will create."""
    if o["preset"] == "mp4":
        return [("MP4", mp4_name(src, o.get("out_dir")))]
    outs = [("ProRes", out_name(src, o["preset"], o.get("out_dir")))]
    if o.get("proxy"):
        outs.append(("MP4", mp4_name(src, o.get("out_dir"))))
    return outs


def run_ffmpeg(cmd, total_sec, on_progress=None, proc_holder=None):
    """Runs ffmpeg, reports progress 0..1, returns (ok, tail_of_log)."""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         encoding="utf-8", errors="replace", creationflags=NOWIN)
    if proc_holder is not None:
        proc_holder["p"] = p
    tail = []
    for line in p.stdout:
        line = line.strip()
        m = re.match(r"out_time_(?:us|ms)=(\d+)", line)
        if m and total_sec and on_progress:
            on_progress(min(int(m.group(1)) / 1e6 / total_sec, 1.0))
        elif line and not line.startswith(("frame=", "fps=", "stream_", "bitrate=", "total_size=", "out_time",
                                            "dup_frames=", "drop_frames=", "speed=", "progress=")):
            tail.append(line)
            tail = tail[-30:]
    p.wait()
    return p.returncode == 0, "\n".join(tail)


def convert_one(ff, src, o, say=None, on_progress=None, holder=None, on_result=None):
    """Whole job for one AVI: detect field order, then write the planned output files.
    o: dict(preset, field('auto'|'tff'|'bff'), fix_rate, profile, audio, proxy, out_dir, trim, crf,
            destripe)  -- destripe is the stripe-removal strength 0..1 (default 1.0, 0 = off)
    on_result(kind, path, state, note) is called with state 'waiting' | 'working' | 'ok' | 'fail'.
    Returns True if every file was written."""
    say = say or (lambda s: None)
    on_progress = on_progress or (lambda f: None)
    on_result = on_result or (lambda *a: None)
    outs = planned_outputs(src, o)
    for kind, path in outs:
        on_result(kind, path, "waiting", "")
    slot_us = avi_slot_us(src)
    stalls = avi_stalls(src) if o["fix_rate"] and slot_us else []
    for after, n in stalls:
        say(f"映像が止まっていた箇所を検出({after}フィールド目付近、約{n * SLOT_US_NTSC / 1e6:.1f}秒)。"
            "静止画で補って音声と同期させます")
    if o["fix_rate"] and not slot_us:
        say("AVIヘッダを読めませんでした(欠落フィールドの補正は行いません)")
    field, note = o["field"], ""
    if field == "auto":
        say("フィールド順を判定中…")
        field, detail = detect_field_order(ff, src, slot_us, stalls=stalls)
        say(detail)
        note = f"{field} (自動判定)"
    else:
        note = f"{field} (手動指定)"
    total = real_duration(ff, src)
    for i, (kind, path) in enumerate(outs):
        lo, hi = i / len(outs), (i + 1) / len(outs)
        on_result(kind, path, "working", note)
        say(f"{kind} を書き出し中: {Path(path).name}")
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        if kind == "ProRes":
            cmd = build_cmd(ff, src, path, o["preset"], field, o["fix_rate"], o["profile"], o["audio"],
                            slot_us, True, o["trim"], o.get("destripe", DEFAULT_DESTRIPE), stalls)
        else:
            cmd = build_mp4_cmd(ff, src, path, field, o["fix_rate"], slot_us, 0, o["audio"], True,
                                o["trim"], o["crf"], o.get("destripe", DEFAULT_DESTRIPE), stalls)
        ok, tail = run_ffmpeg(cmd, total, lambda f, lo=lo, hi=hi: on_progress(lo + f * (hi - lo)), holder)
        if not ok:
            on_result(kind, path, "fail", tail.splitlines()[-1] if tail else "ffmpeg エラー")
            say(f"失敗: {Path(path).name}\n{tail}")
            return False
        on_result(kind, path, "ok", note)
    on_progress(1.0)
    return True


def human_size(n):
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


def reveal(path):
    """Open the folder in Explorer with the file selected."""
    path = Path(path)
    try:
        if os.name == "nt":
            subprocess.Popen(f'explorer /select,"{path}"' if path.exists() else f'explorer "{path.parent}"')
        elif hasattr(os, "startfile"):
            os.startfile(str(path.parent))
        else:
            subprocess.Popen(["xdg-open", str(path.parent)])
    except Exception:
        pass


# ------------------------------------------------------------------- CLI
def cli(argv):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("inputs", nargs="+")
    ap.add_argument("--preset", default=DEFAULT_PRESET, choices=list(PRESETS))
    ap.add_argument("--field", default="auto", choices=["auto", "tff", "bff"])
    ap.add_argument("--trim", type=int, default=DEFAULT_TRIM, help="rows trimmed at top and bottom (0,2,4,6,8)")
    ap.add_argument("--crf", type=int, default=DEFAULT_CRF, help="MP4 quality (lower = better/larger)")
    ap.add_argument("--no-rate-fix", action="store_true")
    ap.add_argument("--profile", default="422 HQ", choices=list(PROFILES))
    ap.add_argument("--no-audio", action="store_true")
    ap.add_argument("--no-destripe", action="store_true",
                    help="斜め縞ノイズ除去を無効にする")
    ap.add_argument("--destripe-strength", type=float, default=DEFAULT_DESTRIPE,
                    help="縞ノイズ除去の強さ 0..1 (既定 1.0)")
    ap.add_argument("--with-mp4", action="store_true", help="ProRes presets: also make the MP4")
    ap.add_argument("--out-dir")
    ap.add_argument("--ffmpeg")
    ap.add_argument("--version", action="version", version="MiniDVR2ProRes " + __version__)
    a = ap.parse_args(argv)
    ff = find_ffmpeg(a.ffmpeg)
    if not ff:
        sys.exit("ffmpeg not found. Put ffmpeg.exe next to this program or pass --ffmpeg.")
    if not 0.0 <= a.destripe_strength <= 1.0:
        sys.exit("--destripe-strength は 0..1 で指定してください")
    o = dict(preset=a.preset, field=a.field, fix_rate=not a.no_rate_fix, profile=PROFILES[a.profile],
             audio=not a.no_audio, proxy=a.with_mp4, out_dir=a.out_dir, trim=a.trim, crf=a.crf,
             destripe=0.0 if a.no_destripe else a.destripe_strength)
    results = []
    for src in a.inputs:
        print(src)
        state = {}
        def res(kind, path, st, note, state=state):
            state[(kind, str(path))] = st
            if st in ("ok", "fail"):
                results.append((st, str(path), kind, note))
        convert_one(ff, src, o, say=lambda s: print("  " + s),
                    on_progress=lambda f: print(f"\r  {f * 100:5.1f}%", end="", flush=True), on_result=res)
        print()
    print("\n=== 結果 ===")
    for st, path, kind, note in results:
        size = human_size(Path(path).stat().st_size) if st == "ok" and Path(path).exists() else ""
        print(f"  {'OK  ' if st == 'ok' else 'FAIL'}  {Path(path).name}  [{kind}]  {size}  {note}")


# ------------------------------------------------------------------- GUI
def gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox, font as tkfont

    cfg = {}
    try:
        cfg = json.loads(CFG_PATH.read_text(encoding="utf-8"))
    except Exception:
        pass

    root = tk.Tk()
    root.title(f"MiniDVR → ProRes / MP4  V{__version__}  (NTSC / DaVinci Resolve 用)")
    root.report_callback_exception = lambda e, v, t: messagebox.showerror("エラー", f"{e.__name__}: {v}")
    try:
        import ctypes; ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

    ff = find_ffmpeg(cfg.get("ffmpeg"))
    while not ff:
        messagebox.showinfo("ffmpeg が必要です", "ffmpeg.exe を指定してください。")
        p = filedialog.askopenfilename(title="ffmpeg.exe", filetypes=[("ffmpeg.exe", "ffmpeg.exe")])
        if not p:
            return
        if ffmpeg_ok(p):
            ff = p; cfg["ffmpeg"] = p
        else:
            messagebox.showerror("エラー", "このファイルは ffmpeg として動作しません。")

    files, q, holder = [], queue.Queue(), {}
    busy = {"v": False}
    stats = {"ok": 0, "fail": 0, "last": None}

    main = ttk.Frame(root, padding=10); main.pack(fill="both", expand=True)

    # ---- input files
    fr = ttk.LabelFrame(main, text="変換する AVI", padding=6); fr.pack(fill="x")
    lb = tk.Listbox(fr, height=4, selectmode="extended"); lb.pack(side="left", fill="both", expand=True)
    bf = ttk.Frame(fr); bf.pack(side="left", padx=6, fill="y")

    def add_files():
        for p in filedialog.askopenfilenames(filetypes=[("AVI", "*.avi *.AVI"), ("all", "*.*")]):
            if p not in files:
                files.append(p); lb.insert("end", p)

    def add_folder():
        d = filedialog.askdirectory()
        if d:
            for p in sorted(Path(d).rglob("*")):
                if p.suffix.lower() == ".avi" and str(p) not in files:
                    files.append(str(p)); lb.insert("end", str(p))

    def remove():
        for i in reversed(lb.curselection()):
            lb.delete(i); files.pop(i)

    for t, c in (("追加…", add_files), ("フォルダから…", add_folder), ("削除", remove)):
        ttk.Button(bf, text=t, command=c).pack(fill="x", pady=2)

    # ---- settings
    of = ttk.LabelFrame(main, text="設定", padding=6); of.pack(fill="x", pady=8)
    names = {v: k for k, v in PRESETS.items()}
    ttk.Label(of, text="出力").grid(row=0, column=0, sticky="w")
    pc = ttk.Combobox(of, state="readonly", width=64, values=list(PRESETS.values()))
    pc.set(PRESETS.get(cfg.get("preset3", DEFAULT_PRESET), PRESETS[DEFAULT_PRESET]))
    pc.grid(row=0, column=1, columnspan=4, sticky="ew")

    ttk.Label(of, text="トリミング(px)").grid(row=1, column=0, sticky="w")
    trim = tk.IntVar(value=int(cfg.get("trim", DEFAULT_TRIM)))
    tk.Spinbox(of, values=(0, 2, 4, 6, 8), width=4, textvariable=trim, wrap=True).grid(row=1, column=1, sticky="w")
    ttk.Label(of, text="上下の端(と左右を比例して)を削り、上端の黒い線を隠します。4:3のまま",
              foreground="#666").grid(row=1, column=2, columnspan=3, sticky="w")

    ttk.Label(of, text="MP4画質 CRF").grid(row=2, column=0, sticky="w")
    crf = tk.IntVar(value=int(cfg.get("crf", DEFAULT_CRF)))
    tk.Spinbox(of, from_=12, to=28, width=4, textvariable=crf).grid(row=2, column=1, sticky="w")
    ttk.Label(of, text="小さいほど高画質で大きいファイル(既定 18)", foreground="#666"
              ).grid(row=2, column=2, columnspan=3, sticky="w")

    prof = tk.StringVar(value=cfg.get("profile", "422 HQ"))
    ttk.Label(of, text="ProRes").grid(row=3, column=0, sticky="w")
    ttk.Combobox(of, textvariable=prof, values=list(PROFILES), state="readonly", width=8
                 ).grid(row=3, column=1, sticky="w")
    field = tk.StringVar(value=cfg.get("field2", "auto"))
    ttk.Label(of, text="フィールド順").grid(row=3, column=2, sticky="e")
    ttk.Combobox(of, textvariable=field, values=["auto", "tff", "bff"], state="readonly", width=6
                 ).grid(row=3, column=3, sticky="w")
    ttk.Label(of, text="(auto = 映像から自動判定)", foreground="#666").grid(row=3, column=4, sticky="w")

    prx = tk.BooleanVar(value=cfg.get("proxy", False))
    ttk.Checkbutton(of, text="ProRes の時は、MP4 も一緒に作る", variable=prx
                    ).grid(row=4, column=0, columnspan=5, sticky="w")
    fix = tk.BooleanVar(value=cfg.get("fix", True))
    ttk.Checkbutton(of, text="時間軸を補正する(NTSC 59.94 に合わせ、欠落フィールドを補う)", variable=fix
                    ).grid(row=5, column=0, columnspan=5, sticky="w")
    aud = tk.BooleanVar(value=cfg.get("audio", True))
    ttk.Checkbutton(of, text="音声を含める", variable=aud).grid(row=6, column=0, columnspan=5, sticky="w")
    ds_on = tk.BooleanVar(value=cfg.get("destripe_on", True))
    ttk.Checkbutton(of, text="斜め縞ノイズを除去する", variable=ds_on).grid(row=7, column=0, columnspan=2, sticky="w")
    ttk.Label(of, text="強さ(%)").grid(row=7, column=2, sticky="e")
    ds_pct = tk.IntVar(value=int(cfg.get("destripe_pct", 100)))
    tk.Spinbox(of, from_=10, to=100, increment=10, width=4, textvariable=ds_pct).grid(row=7, column=3, sticky="w")
    ttk.Label(of, text="干渉縞と色副搬送波の漏れを消します", foreground="#666").grid(row=7, column=4, sticky="w")
    outdir = tk.StringVar(value=cfg.get("outdir", ""))
    ttk.Label(of, text="保存先(空欄=元と同じ場所)").grid(row=8, column=0, columnspan=2, sticky="w")
    ttk.Entry(of, textvariable=outdir, width=44).grid(row=8, column=2, columnspan=2, sticky="ew")
    ttk.Button(of, text="選択…", command=lambda: outdir.set(filedialog.askdirectory() or outdir.get())
                ).grid(row=8, column=4)
    openafter = tk.BooleanVar(value=cfg.get("openafter", False))
    ttk.Checkbutton(of, text="完了したら出力フォルダを開く", variable=openafter
                    ).grid(row=9, column=0, columnspan=5, sticky="w")
    of.columnconfigure(3, weight=1)

    # ---- run controls
    br = ttk.Frame(main); br.pack(fill="x")
    ttk.Button(br, text="3秒テスト", command=lambda: start(True)).pack(side="left")
    ttk.Button(br, text="キャンセル", command=lambda: cancel()).pack(side="right")
    ttk.Button(br, text="  変換  ", command=lambda: start(False)).pack(side="right", padx=6)

    pb = ttk.Progressbar(main, maximum=1.0); pb.pack(fill="x", pady=(8, 0))
    status = tk.StringVar(value="AVI を追加して「変換」を押してください。")
    ttk.Label(main, textvariable=status, wraplength=760).pack(anchor="w", pady=2)

    # ---- results: file name and status side by side
    rf = ttk.LabelFrame(main, text="出力結果", padding=6); rf.pack(fill="both", expand=True, pady=(6, 0))
    big = tkfont.Font(family=tkfont.nametofont("TkDefaultFont").actual("family"), size=11, weight="bold")
    summary = tk.StringVar(value="")
    lbl_sum = ttk.Label(rf, textvariable=summary, font=big); lbl_sum.pack(anchor="w", pady=(0, 4))
    cols = ("state", "file", "kind", "size", "note")
    tv = ttk.Treeview(rf, columns=cols, show="headings", height=6, selectmode="browse")
    for c, t, w in (("state", "状態", 90), ("file", "出力ファイル", 330), ("kind", "種類", 60),
                    ("size", "サイズ", 80), ("note", "備考", 200)):
        tv.heading(c, text=t); tv.column(c, width=w, anchor="w", stretch=(c == "file"))
    tv.tag_configure("ok", foreground="#0a7a0a"); tv.tag_configure("fail", foreground="#c00000")
    tv.tag_configure("working", foreground="#0050c0"); tv.tag_configure("waiting", foreground="#777777")
    sb = ttk.Scrollbar(rf, orient="vertical", command=tv.yview); tv.configure(yscrollcommand=sb.set)
    tv.pack(side="left", fill="both", expand=True); sb.pack(side="left", fill="y")
    paths = {}                                          # tree item id -> full path

    def selected_or_last():
        sel = tv.selection()
        if sel and sel[0] in paths:
            return paths[sel[0]]
        return stats["last"]

    def open_folder():
        p = selected_or_last()
        if p:
            reveal(p)
        else:
            messagebox.showinfo("出力がありません", "まだ出力されたファイルがありません。")

    tv.bind("<Double-1>", lambda e: open_folder())
    rb = ttk.Frame(main); rb.pack(fill="x", pady=(6, 0))
    ttk.Button(rb, text="出力フォルダを開く(選択したファイルを表示)", command=open_folder).pack(side="left")
    ttk.Label(rb, text="  ※ 一覧をダブルクリックでも開きます", foreground="#666").pack(side="left")

    STATE_TEXT = {"waiting": "待機中", "working": "変換中…", "ok": "✔ 完了", "fail": "✘ 失敗"}

    def on_result(kind, path, st, note):
        q.put(("result", kind, str(path), st, note))

    def options():
        return dict(preset=names[pc.get()], field=field.get(), fix_rate=fix.get(), profile=PROFILES[prof.get()],
                    audio=aud.get(), proxy=prx.get(), out_dir=outdir.get() or None,
                    trim=int(trim.get()), crf=int(crf.get()),
                    destripe=(int(ds_pct.get()) / 100.0 if ds_on.get() else 0.0))

    def save_cfg():
        cfg.update(preset3=names[pc.get()], profile=prof.get(), field2=field.get(), fix=fix.get(),
                   audio=aud.get(), proxy=prx.get(), outdir=outdir.get(), ffmpeg=ff,
                   trim=int(trim.get()), crf=int(crf.get()), openafter=openafter.get(),
                   destripe_on=ds_on.get(), destripe_pct=int(ds_pct.get()))
        try:
            CFG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def work(items, test):
        o = options()
        if test:                                   # 3-second check clip (MP4 settings)
            src = items[0]
            q.put(("status", "3秒テストを作成中…"))
            slot_us = avi_slot_us(src)
            stalls = avi_stalls(src) if o["fix_rate"] and slot_us else []
            fld = o["field"]
            if fld == "auto":
                fld, note = detect_field_order(ff, src, slot_us, stalls=stalls)
                q.put(("status", note))
            dst = Path(tempfile.gettempdir()) / f"mdvr_test_{Path(src).stem}.mp4"
            ok, tail = run_ffmpeg(build_mp4_cmd(ff, src, dst, fld, o["fix_rate"], slot_us, 3, False, True,
                                                o["trim"], o["crf"], o.get("destripe", DEFAULT_DESTRIPE), stalls),
                                  3, lambda f: q.put(("prog", f)), holder)
            q.put(("done_test", "テスト動画を作りました(再生します)" if ok else f"失敗\n{tail}", str(dst) if ok else None))
            return
        for n, src in enumerate(items, 1):
            say = lambda s, n=n, src=src: q.put(("status", f"({n}/{len(items)}) {Path(src).name}: {s}"))
            convert_one(ff, src, o, say, lambda f, n=n: q.put(("prog", (n - 1 + f) / len(items))),
                        holder, on_result)
        q.put(("done", "", None))

    def start(test=False):
        if busy["v"]:
            return
        items = files[:1] if test else files
        if not items:
            return messagebox.showinfo("AVIがありません", "先に AVI を追加してください。")
        save_cfg(); busy["v"] = True; pb["value"] = 0
        if not test:
            tv.delete(*tv.get_children()); paths.clear()
            stats.update(ok=0, fail=0, last=None); summary.set("変換中…")

        def safe():
            try:
                work(list(items), test)
            except Exception as e:                       # keep the UI usable after any failure
                q.put(("status", f"エラー: {e}")); q.put(("done", "", None))
        threading.Thread(target=safe, daemon=True).start()

    def cancel():
        p = holder.get("p")
        if p and p.poll() is None:
            p.terminate()

    def poll():
        try:
            while True:
                m = q.get_nowait()
                if m[0] == "prog":
                    pb["value"] = m[1]
                elif m[0] == "status":
                    status.set(m[1])
                elif m[0] == "result":
                    _, kind, path, st, note = m
                    if path not in paths.values():
                        iid = tv.insert("", "end", values=("", Path(path).name, kind, "", ""))
                        paths[iid] = path
                    iid = next(i for i, p in paths.items() if p == path)
                    size = human_size(Path(path).stat().st_size) if st == "ok" and Path(path).exists() else ""
                    tv.item(iid, values=(STATE_TEXT[st], Path(path).name, kind, size, note), tags=(st,))
                    tv.see(iid)
                    if st == "ok":
                        stats["ok"] += 1; stats["last"] = path
                    elif st == "fail":
                        stats["fail"] += 1
                elif m[0] == "done_test":
                    busy["v"] = False; status.set(m[1].splitlines()[0])
                    if m[2] and hasattr(os, "startfile"):
                        os.startfile(m[2])
                elif m[0] == "done":
                    busy["v"] = False; pb["value"] = 1.0
                    ok, fail = stats["ok"], stats["fail"]
                    if fail:
                        summary.set(f"⚠ 完了 {ok} 件 / 失敗 {fail} 件")
                        status.set("失敗した項目があります。一覧の備考を確認してください。")
                    elif ok:
                        summary.set(f"✔ すべて完了しました({ok} ファイル)")
                        status.set("出力したフォルダは、下のボタンかダブルクリックで開けます。")
                        if openafter.get() and stats["last"]:
                            reveal(stats["last"])
                    else:
                        summary.set("出力はありません(キャンセルされました)")
        except queue.Empty:
            pass
        root.after(100, poll)

    root.after(100, poll)
    root.mainloop()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        cli(sys.argv[1:])
    else:
        gui()
