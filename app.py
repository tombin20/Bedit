import os, sys, re, json, uuid, shutil, subprocess, threading, unicodedata, textwrap, webbrowser, time, logging, urllib.request, zipfile, hashlib, mimetypes
from flask import Flask, request, jsonify, send_file, send_from_directory
from werkzeug.utils import secure_filename

FROZEN = getattr(sys, "frozen", False)
APP_DIR = os.path.dirname(sys.executable) if FROZEN else os.path.dirname(os.path.abspath(__file__))
RES_DIR = getattr(sys, "_MEIPASS", APP_DIR)
HOME = os.path.join(os.path.expanduser("~"), "AIVideoEditor")
JOBS, OUT, MODELS, MEDIA_DIR, CACHE = (os.path.join(HOME, d) for d in ("jobs", "output", "models", "media", "cache"))
for d in (JOBS, OUT, MODELS, MEDIA_DIR, CACHE):
    os.makedirs(d, exist_ok=True)

def tool(name):
    exe = name + (".exe" if os.name == "nt" else "")
    p = os.path.join(APP_DIR, "bin", exe)
    return p if os.path.exists(p) else (shutil.which(name) or exe)

FFMPEG, FFPROBE = tool("ffmpeg"), tool("ffprobe")
NOWIN = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
STATE = {}

# ---------- Phiên bản + kho GitHub (workflow tự ghi vào version.json khi build) ----------
def load_cfg():
    for base in (RES_DIR, APP_DIR):
        p = os.path.join(base, "version.json")
        if os.path.exists(p):
            try:
                with open(p, encoding="utf-8-sig") as f:
                    return json.load(f)
            except Exception:
                pass
    return {"version": "0.0.0", "repo": ""}

CFG = load_cfg()
VERSION = str(CFG.get("version", "0.0.0")).lstrip("vV")
REPO = (os.environ.get("AIVE_REPO") or CFG.get("repo") or "").strip()
EXE_NAME = "AIVideoEditor.exe"

# ---------- Hiểu câu lệnh (không cần AI, không tốn token) ----------
def norm(s):
    s = s.lower().replace("đ", "d")
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")

def parse(cmd, has_music):
    t = norm(cmd)
    has = lambda *ks: any(k in t for k in ks)
    p = {"silence": has("khoang lang", "im lang", "doan thua", "cat bo", "cat khoang", "bo doan")}
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*x\b|\bx\s*(\d+(?:[.,]\d+)?)", t)
    sp = 1.0
    if has("tang toc", "nhanh", "speed"):
        sp = float((m.group(1) or m.group(2)).replace(",", ".")) if m else (2.0 if has("gap doi") else 1.5)
    elif has("cham", "slow"):
        sp = 0.5
    p["speed"] = max(0.25, min(sp, 8.0))
    p["subs"] = has("phu de", "sub", "caption")
    p["lang"] = "vi" if has("tieng viet") else "en" if has("tieng anh") else None
    p["music"] = has("nhac") and has_music
    p["vol"] = 0.12 if has("nhe") else 0.25
    p["height"] = next((v for k, v in (("4k", 2160), ("2160", 2160), ("1440", 1440), ("1080", 1080), ("720", 720), ("480", 480)) if k in t), 0)
    p["vertical"] = has("shorts", "tiktok", "reels", "9:16", "video doc", "khung doc")
    p["look"] = "cine" if has("cinematic", "dien anh") else "bw" if has("den trang") else ""
    p["fade"] = has("chuyen canh", "fade", "muot")
    s = []
    if p["silence"]: s.append("cắt khoảng lặng")
    if p["speed"] != 1: s.append(f"tốc độ x{p['speed']:g}")
    if p["subs"]: s.append("phụ đề tự động")
    if p["music"]: s.append("nhạc nền")
    if p["vertical"]: s.append("khung dọc 9:16")
    if p["height"]: s.append(f"xuất {p['height']}p")
    if p["look"]: s.append("chỉnh màu " + ("điện ảnh" if p["look"] == "cine" else "đen trắng"))
    if p["fade"]: s.append("fade vào/ra")
    p["summary"] = ", ".join(s)
    return p

# ---------- FFmpeg ----------
def probe(path):
    r = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration:stream=codec_type", "-of", "json", path],
                       capture_output=True, text=True, creationflags=NOWIN)
    d = json.loads(r.stdout)
    return float(d["format"]["duration"]), any(s["codec_type"] == "audio" for s in d["streams"])

def run(job, args, dur, lo, hi, cwd=None):
    cmd = [FFMPEG, "-y", "-hide_banner", "-nostats", "-progress", "pipe:1"] + args
    pr = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=cwd, creationflags=NOWIN)
    err = []
    threading.Thread(target=lambda: [err.append(l) for l in pr.stderr], daemon=True).start()
    for line in pr.stdout:
        if line.startswith("out_time_ms="):
            try:
                job["progress"] = lo + (hi - lo) * min(1, int(line.split("=")[1]) / 1e6 / max(dur, 0.1))
            except ValueError:
                pass
    pr.wait()
    if pr.returncode:
        raise RuntimeError("FFmpeg lỗi:\n" + "".join(err[-15:]))

def keep_segments(path, dur):
    r = subprocess.run([FFMPEG, "-hide_banner", "-i", path, "-af", "silencedetect=noise=-35dB:d=0.7", "-f", "null", "-"],
                       capture_output=True, text=True, creationflags=NOWIN)
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", r.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", r.stderr)]
    segs, cur = [], 0.0
    for i, s in enumerate(starts):
        e = ends[i] if i < len(ends) else dur
        if s - cur > 0.3:
            segs.append((cur, min(s + 0.15, dur)))
        cur = max(e - 0.15, 0)
    if dur - cur > 0.3:
        segs.append((cur, dur))
    return segs

def atempo(f):
    parts = []
    while f > 2: parts.append("atempo=2.0"); f /= 2
    while f < 0.5: parts.append("atempo=0.5"); f /= 0.5
    return parts + [f"atempo={f:.4f}"]

H264 = ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]

# ---------- Thư viện media (video đã nhập) ----------
MEDIA = {}
_LOCKS = {}

def probe_full(path):
    r = subprocess.run([FFPROBE, "-v", "error", "-show_entries",
                        "format=duration:stream=codec_type,width,height,r_frame_rate:stream_side_data=rotation:stream_tags=rotate",
                        "-of", "json", path], capture_output=True, text=True, creationflags=NOWIN)
    d = json.loads(r.stdout or "{}")
    v = next((x for x in d.get("streams", []) if x.get("codec_type") == "video" and x.get("width")), None)
    if not v or "format" not in d:
        raise ValueError("File này không phải video.")
    try:
        dur = float(d["format"]["duration"])
    except (KeyError, ValueError):
        raise ValueError("Không đọc được độ dài video.")
    rot = 0
    for sd in v.get("side_data_list", []):
        if "rotation" in sd:
            rot = int(float(sd["rotation"]))
    if "rotate" in v.get("tags", {}):
        rot = int(float(v["tags"]["rotate"]))
    w, h = int(v["width"]), int(v["height"])
    if abs(rot) % 180 == 90:
        w, h = h, w
    try:
        n, dn = v.get("r_frame_rate", "30/1").split("/")
        fps = float(n) / float(dn)
    except (ValueError, ZeroDivisionError):
        fps = 30.0
    return {"dur": dur, "w": w, "h": h, "fps": fps if 5 <= fps <= 120 else 30.0,
            "hasAudio": any(x.get("codec_type") == "audio" for x in d["streams"])}

def add_media(path, name=None):
    if not os.path.isfile(path):
        raise ValueError("Không tìm thấy file.")
    m = {"id": uuid.uuid4().hex[:8], "path": path, "name": name or os.path.basename(path),
         "size": os.path.getsize(path), "peaks": None, **probe_full(path)}
    MEDIA[m["id"]] = m
    return pub(m)

def pub(m):
    return {k: m[k] for k in ("id", "name", "dur", "w", "h", "fps", "hasAudio", "size")}

def calc_peaks(m):
    """Đo biên độ âm thanh (nén căn bậc hai, 0-255) để vẽ sóng âm và tìm khoảng lặng."""
    n = int(min(max(m["dur"] * 25, 200), 30000))
    r = subprocess.run([FFMPEG, "-v", "error", "-i", m["path"], "-vn", "-ac", "1", "-ar", "4000", "-f", "s16le", "-"],
                       capture_output=True, creationflags=NOWIN)
    try:
        import numpy as np
        a = np.abs(np.frombuffer(r.stdout[: len(r.stdout) // 2 * 2], dtype=np.int16).astype(np.int32))
        if len(a) < n:
            return []
        idx = np.linspace(0, len(a), n + 1).astype(int)[:-1]
        pk = np.maximum.reduceat(a, idx) / 32768.0
        return [int(x) for x in np.minimum(255, np.sqrt(pk) * 255)]
    except ImportError:
        from array import array
        a = array("h"); a.frombytes(r.stdout[: len(r.stdout) // 2 * 2])
        if len(a) < n:
            return []
        step = len(a) / n
        return [int(min(255, ((max(abs(x) for x in a[int(i * step): int((i + 1) * step): 8] or [0]) / 32768.0) ** 0.5) * 255)) for i in range(n)]

# ---------- Dựng timeline nhiều clip ----------
def _cl(v, a, b, d):
    try:
        return max(a, min(float(v), b))
    except (TypeError, ValueError):
        return d

def norm_clip(c):
    m = MEDIA.get(c.get("media"))
    if not m:
        raise RuntimeError("Không tìm thấy video nguồn (app đã được mở lại?). Hãy nhập lại video rồi thử lại.")
    a, b = _cl(c.get("start"), 0, m["dur"], 0), _cl(c.get("end"), 0, m["dur"], m["dur"])
    if b - a < 0.05:
        return None
    return {"m": m, "start": a, "end": b, "speed": _cl(c.get("speed", 1), 0.25, 8, 1), "vol": _cl(c.get("vol", 1), 0, 2, 1),
            "rot": int(_cl(c.get("rot", 0), 0, 359, 0)) // 90 * 90, "flip": bool(c.get("flip")), "zoom": _cl(c.get("zoom", 1), 1, 3, 1),
            "bright": _cl(c.get("bright", 0), -100, 100, 0), "contrast": _cl(c.get("contrast", 0), -100, 100, 0), "sat": _cl(c.get("sat", 0), -100, 100, 0)}

def is_identity(cl):
    if len(cl) != 1:
        return False
    c = cl[0]
    return (c["start"] <= 0.01 and c["end"] >= c["m"]["dur"] - 0.01 and c["speed"] == 1 and abs(c["vol"] - 1) < 0.01 and c["rot"] == 0
            and not c["flip"] and c["zoom"] <= 1.001 and not (c["bright"] or c["contrast"] or c["sat"]))

def out_dims(c):
    w, h = c["m"]["w"], c["m"]["h"]
    if c["rot"] in (90, 270):
        w, h = h, w
    return w // 2 * 2, h // 2 * 2

def render_chunk(job, chunk, W, H, fps, any_audio, out, lo, hi):
    args, parts, tags, outdur = [], [], "", 0.0
    for k, c in enumerate(chunk):
        m, sp = c["m"], c["speed"]
        d = c["end"] - c["start"]
        od = d / sp
        outdur += od
        args += ["-ss", f"{c['start']:.3f}", "-t", f"{d:.3f}", "-i", m["path"]]     # tua thẳng tới đoạn cần, không giải mã cả video
        v = [f"setpts=(PTS-STARTPTS)/{sp}"]
        if c["flip"]:
            v.append("hflip")
        v += {0: [], 90: ["transpose=1"], 180: ["hflip", "vflip"], 270: ["transpose=2"]}[c["rot"]]
        if c["bright"] or c["contrast"] or c["sat"]:
            v.append(f"eq=brightness={c['bright'] / 200:.3f}:contrast={1 + c['contrast'] / 100:.3f}:saturation={1 + c['sat'] / 100:.3f}")
        v.append(f"scale={W}:{H}:force_original_aspect_ratio=decrease")
        if c["zoom"] > 1.001:
            v += [f"scale=trunc(iw*{c['zoom']:.3f}/2)*2:trunc(ih*{c['zoom']:.3f}/2)*2", f"crop=min(iw\\,{W}):min(ih\\,{H})"]
        v += [f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:black", "setsar=1", f"fps={fps}", "format=yuv420p"]
        parts.append(f"[{k}:v]{','.join(v)}[v{k}]")
        if any_audio:
            if m["hasAudio"]:
                a = ["asetpts=PTS-STARTPTS"] + atempo(sp) + [f"volume={c['vol']:.3f}", "aresample=48000", "aformat=sample_fmts=fltp:channel_layouts=stereo"]
                parts.append(f"[{k}:a]{','.join(a)}[a{k}]")
            else:
                parts.append(f"anullsrc=r=48000:cl=stereo:d={od:.3f}[a{k}]")
            tags += f"[v{k}][a{k}]"
        else:
            tags += f"[v{k}]"
    parts.append(f"{tags}concat=n={len(chunk)}:v=1:a={1 if any_audio else 0}[v]" + ("[a]" if any_audio else ""))
    script = out + ".fc.txt"
    open(script, "w", encoding="utf-8").write(";\n".join(parts))
    maps = ["-map", "[v]"] + (["-map", "[a]"] if any_audio else ["-an"])
    run(job, args + ["-filter_complex_script", script] + maps + ["-crf", "18", "-preset", "veryfast"] + H264 + [out], outdur, lo, hi)

def stage0(job, clips, work):
    """Ghép các clip trên timeline (đúng thứ tự, từng clip có tốc độ/âm lượng/xoay/chỉnh màu riêng)."""
    W, H = out_dims(clips[0])
    fps = int(round(clips[0]["m"]["fps"]))
    any_audio = any(c["m"]["hasAudio"] for c in clips)
    total = sum((c["end"] - c["start"]) / c["speed"] for c in clips)
    chunks = [clips[i:i + 20] for i in range(0, len(clips), 20)]
    done, names = 0.0, []
    for i, ch in enumerate(chunks):
        od = sum((c["end"] - c["start"]) / c["speed"] for c in ch)
        name = f"part{i}.mp4"
        render_chunk(job, ch, W, H, fps, any_audio, os.path.join(work, name), 0.2 * done / total, 0.2 * (done + od) / total)
        done += od
        names.append(name)
    if len(names) == 1:
        return os.path.join(work, names[0]), total, any_audio, W, H
    open(os.path.join(work, "parts.txt"), "w", encoding="utf-8").write("".join(f"file '{n}'\n" for n in names))
    run(job, ["-f", "concat", "-safe", "0", "-i", "parts.txt", "-c", "copy", "-movflags", "+faststart", "stage0.mp4"], total, 0.2, 0.2, cwd=work)
    return os.path.join(work, "stage0.mp4"), total, any_audio, W, H

# ---------- Chữ trên video (xuất ra ASS, vẽ bằng libass như phụ đề) ----------
def ass_time(x):
    x = max(0.0, x)
    return f"{int(x // 3600)}:{int(x % 3600 // 60):02}:{x % 60:05.2f}"

def ass_color(h):
    h = (h or "#ffffff").lstrip("#")
    h = h if re.fullmatch(r"[0-9a-fA-F]{6}", h) else "ffffff"
    return f"&H00{h[4:6]}{h[2:4]}{h[0:2]}&".upper()

def make_ass(texts, W, H, total, speed, path):
    lines = ["[Script Info]", "ScriptType: v4.00+", f"PlayResX: {W}", f"PlayResY: {H}", "WrapStyle: 2", "",
             "[V4+ Styles]",
             "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding",
             f"Style: T,Arial,{round(H * 0.06)},&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,{max(1, round(H * 0.004))},0,5,0,0,0,1",
             f"Style: B,Arial,{round(H * 0.06)},&H00FFFFFF,&H000000FF,&H99000000,&H00000000,0,0,0,0,100,100,0,0,3,{max(2, round(H * 0.012))},0,5,0,0,0,1",
             "", "[Events]", "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text"]
    for t in texts:
        a, b = t["start"] / speed, min(t["end"], total) / speed
        if b - a < 0.05 or not t["text"].strip():
            continue
        txt = re.sub(r"[{}\\]", "", t["text"]).replace("\r", "").replace("\n", "\\N")
        fs = max(8, round(H * t["size"] / 100))
        ov = f"{{\\an5\\pos({t['x'] * W:.0f},{t['y'] * H:.0f})\\fs{fs}\\c{ass_color(t['color'])}" + ("\\b1" if t["bold"] else "") + "}"
        lines.append(f"Dialogue: 0,{ass_time(a)},{ass_time(b)},{'B' if t['box'] else 'T'},,0,0,0,,{ov}{txt}")
    open(path, "w", encoding="utf-8-sig").write("\n".join(lines) + "\n")

def norm_text(t):
    s, e = _cl(t.get("start"), 0, 1e6, 0), _cl(t.get("end"), 0, 1e6, 0)
    return {"text": str(t.get("text", ""))[:300], "start": s, "end": e, "x": _cl(t.get("x"), 0, 1, 0.5), "y": _cl(t.get("y"), 0, 1, 0.8),
            "size": _cl(t.get("size"), 2, 30, 6), "color": str(t.get("color", "#ffffff")), "bold": bool(t.get("bold")), "box": bool(t.get("box"))}

def stage1(job, src, work, dur, has_audio, plan, lo=0.0):
    vf, af, newdur = [], [], dur
    if plan["silence"]:
        segs = keep_segments(src, dur)
        if not segs:
            raise RuntimeError("Không tìm thấy đoạn nào có tiếng nói.")
        expr = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in segs)
        vf += [f"select='{expr}'", "setpts=N/FRAME_RATE/TB"]
        af += [f"aselect='{expr}'", "asetpts=N/SR/TB"]
        newdur = sum(b - a for a, b in segs)
    if plan["speed"] != 1:
        vf.append(f"setpts=PTS/{plan['speed']}")
        af += atempo(plan["speed"])
        newdur /= plan["speed"]
    if not vf:
        return src, dur
    out = os.path.join(work, "stage1.mp4")
    open(os.path.join(work, "vf.txt"), "w").write(",".join(vf))
    a = ["-i", src, "-filter_script:v", os.path.join(work, "vf.txt")]
    if has_audio:
        open(os.path.join(work, "af.txt"), "w").write(",".join(af))
        a += ["-filter_script:a", os.path.join(work, "af.txt")]
    else:
        a += ["-an"]
    run(job, a + ["-crf", "18", "-preset", "veryfast"] + H264 + [out], dur, lo, 0.4)
    return out, newdur

# ---------- Whisper ----------
def ts(x):
    return f"{int(x // 3600):02}:{int(x % 3600 // 60):02}:{x % 60:06.3f}".replace(".", ",")

def make_srt(job, path, work, lang, size, dur, width):
    from faster_whisper import WhisperModel
    def do(dev, ct):
        m = WhisperModel(size, device=dev, compute_type=ct, download_root=MODELS)
        segs, _ = m.transcribe(path, language=lang, vad_filter=True)
        out = []
        for s in segs:
            out.append(s)
            job["progress"] = 0.4 + 0.2 * min(1, s.end / max(dur, 0.1))
        return out
    try:
        import ctranslate2
        cuda = ctranslate2.get_cuda_device_count() > 0
    except Exception:
        cuda = False
    try:
        segs = do("cuda", "float16") if cuda else do("cpu", "int8")
    except Exception:
        segs = do("cpu", "int8")
    with open(os.path.join(work, "subs.srt"), "w", encoding="utf-8") as f:
        for i, s in enumerate(segs, 1):
            f.write(f"{i}\n{ts(s.start)} --> {ts(s.end)}\n{textwrap.fill(s.text.strip(), width)}\n\n")
    return bool(segs)

# ---------- Xuất cuối ----------
def final(job, src, work, dur, has_audio, plan, music, out, has_srt, has_ass=False):
    vf = []
    if has_ass:
        vf.append("ass=overlay.ass")
    if plan["look"] == "cine":
        vf.append("eq=contrast=1.12:saturation=1.15:brightness=-0.02,colorbalance=rs=-0.05:bs=0.08:rh=0.06:bh=-0.04")
    elif plan["look"] == "bw":
        vf.append("hue=s=0,eq=contrast=1.1")
    h = plan["height"]
    if plan["vertical"]:
        vf += ["crop='min(iw,ih*9/16)':ih", f"scale=-2:{h or 1920}"]
    elif h:
        vf.append(f"scale=-2:{h}")
    if has_srt:
        vf.append("subtitles=subs.srt:force_style='FontName=Arial,FontSize=20,Outline=2,Shadow=0,MarginV=25'")
    if plan["fade"] and dur > 2:
        vf.append(f"fade=t=in:st=0:d=0.5,fade=t=out:st={dur - 0.5:.2f}:d=0.5")
    if not vf and not music:
        shutil.copy2(src, out)
        return
    fc = "[0:v]" + (",".join(vf) if vf else "null") + "[v]"
    a = ["-i", src]
    if music:
        a += ["-stream_loop", "-1", "-i", music]
        tail = f",afade=t=out:st={max(dur - 1, 0):.2f}:d=1" if dur > 3 else ""
        if has_audio:
            fc += f";[1:a]volume={plan['vol']}[m];[0:a][m]amix=inputs=2:duration=first:dropout_transition=0,volume=2{tail}[aout]"
        else:
            fc += f";[1:a]volume={plan['vol'] * 3}{tail}[aout]"
        amap = ["-map", "[aout]", "-t", f"{dur:.2f}"]
    else:
        amap = ["-map", "0:a?"]
    open(os.path.join(work, "fc.txt"), "w", encoding="utf-8").write(fc)
    run(job, a + ["-filter_complex_script", "fc.txt", "-map", "[v]"] + amap + ["-crf", "20", "-preset", "medium"] + H264 + [out],
        dur, 0.6, 1.0, cwd=work)

def worker(jid, proj, mpath, cmd, size):
    job = STATE[jid]
    work = os.path.join(JOBS, jid)
    try:
        clips = [c for c in (norm_clip(x) for x in proj.get("clips", [])) if c]
        if not clips:
            raise RuntimeError("Timeline đang trống. Hãy thêm video vào timeline.")
        texts = [t for t in (norm_text(x) for x in proj.get("texts", [])) if t["text"].strip()]
        any_audio = any(c["m"]["hasAudio"] for c in clips)
        plan = parse(cmd, bool(mpath))
        if not any_audio:
            plan["silence"] = plan["subs"] = False
        ident = is_identity(clips)
        steps = ([] if ident else [f"ghép {len(clips)} đoạn"]) + ([f"{len(texts)} đoạn chữ"] if texts else []) + ([plan["summary"]] if plan["summary"] else [])
        if not steps:
            raise RuntimeError("Chưa có gì để xuất. Hãy cắt video, thêm chữ/hiệu ứng hoặc nhập lệnh.")
        summary = ", ".join(steps)
        job["log"] = "Kế hoạch: " + summary
        if ident:
            c0 = clips[0]
            cur, d0, ha = c0["m"]["path"], c0["m"]["dur"], c0["m"]["hasAudio"]
            W, H = out_dims(c0)
        else:
            job["log"] = "Đang dựng các đoạn trên timeline..."
            cur, d0, ha, W, H = stage0(job, clips, work)
        cur, d2 = stage1(job, cur, work, d0, ha, plan, 0 if ident else 0.2)
        has_ass = False
        if texts:
            make_ass(texts, W, H, d0, plan["speed"], os.path.join(work, "overlay.ass"))
            has_ass = True
        has_srt = False
        if plan["subs"]:
            job["log"] = "Đang nhận diện giọng nói (lần đầu sẽ tải model, hơi lâu)..."
            has_srt = make_srt(job, cur, work, plan["lang"], size, d2, 22 if plan["vertical"] else 42)
        job["log"] = "Đang xuất video..."
        stem = secure_filename(os.path.splitext(clips[0]["m"]["name"])[0]) or "video"
        out = os.path.join(OUT, f"{stem}_edited_{jid}.mp4")
        final(job, cur, work, d2, ha, plan, mpath if plan["music"] else None, out, has_srt, has_ass)
        job.update(status="done", progress=1.0, out=out, log="Xong! " + summary)
    except Exception as e:
        job.update(status="error", error=str(e))

# ---------- Tự cập nhật từ GitHub Releases ----------
UA = {"User-Agent": "AIVideoEditor-updater", "Accept": "application/vnd.github+json"}
UPD = {"state": "idle", "current": VERSION, "latest": "", "notes": "", "progress": 0.0, "error": "", "url": "", "size": 0, "digest": ""}

def vtuple(v):
    nums = [int(x) for x in re.findall(r"\d+", str(v).split("-")[0])][:3]
    return tuple(nums + [0] * (3 - len(nums)))

def http_json(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=10) as r:
        return json.load(r)

def check_update():
    if not REPO:
        UPD.update(state="error", error="Bản này chưa gắn với kho GitHub nào (xem version.json).")
        return
    UPD.update(state="checking", error="")
    try:
        rel = http_json(f"https://api.github.com/repos/{REPO}/releases/latest")
        tag = rel.get("tag_name", "")
        prefix = f"https://github.com/{REPO}/releases/download/"
        asset = next((a for a in rel.get("assets", [])
                      if a["name"].lower().endswith(".zip") and "windows" in a["name"].lower()
                      and a.get("browser_download_url", "").startswith(prefix)), None)
        if asset and vtuple(tag) > vtuple(VERSION):
            UPD.update(state="available", latest=tag.lstrip("vV"), notes=(rel.get("body") or "").strip()[:1500],
                       url=asset["browser_download_url"], size=asset.get("size", 0), digest=(asset.get("digest") or ""))
        else:
            UPD.update(state="none", latest=tag.lstrip("vV") or VERSION)
    except Exception as e:
        UPD.update(state="error", error=f"Không kiểm tra được cập nhật: {e}")

def quit_app():
    try:
        import webview
        for w in webview.windows:
            w.destroy()
    except Exception:
        pass
    os._exit(0)

def apply_script(src, dst, exe, base):
    q = lambda x: "'" + x.replace("'", "''") + "'"
    return f"""$ErrorActionPreference = 'SilentlyContinue'
$p = {os.getpid()}
while (Get-Process -Id $p) {{ Start-Sleep -Milliseconds 400 }}
Start-Sleep -Seconds 1
robocopy {q(src)} {q(dst)} /E /R:5 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
Start-Process -FilePath {q(exe)}
Remove-Item -LiteralPath {q(base)} -Recurse -Force
Remove-Item -LiteralPath $MyInvocation.MyCommand.Path -Force
"""

def do_update():
    try:
        UPD.update(state="downloading", progress=0.0, error="")
        t = os.path.join(APP_DIR, ".write_test")
        try:
            open(t, "w").close(); os.remove(t)
        except OSError:
            raise RuntimeError("Thư mục cài đặt không cho ghi file. Hãy đặt app ở nơi như Desktop hoặc Documents (không phải Program Files).")
        base = os.path.join(HOME, "update")
        shutil.rmtree(base, ignore_errors=True)
        os.makedirs(base)
        zp = os.path.join(base, "update.zip")
        h = hashlib.sha256()
        with urllib.request.urlopen(urllib.request.Request(UPD["url"], headers=UA), timeout=30) as r, open(zp, "wb") as f:
            total = int(r.headers.get("Content-Length") or UPD["size"] or 0)
            got = 0
            while True:
                b = r.read(1 << 20)
                if not b:
                    break
                f.write(b); h.update(b); got += len(b)
                if total:
                    UPD["progress"] = min(0.9, got / total * 0.9)
        d = UPD["digest"]
        if d.startswith("sha256:") and d[7:].lower() != h.hexdigest():
            raise RuntimeError("File tải về bị lỗi (sai mã kiểm tra). Hãy thử lại.")
        UPD.update(state="installing", progress=0.92)
        new = os.path.join(base, "new")
        with zipfile.ZipFile(zp) as z:
            z.extractall(new)
        os.remove(zp)
        src = new
        if not os.path.exists(os.path.join(src, EXE_NAME)):
            src = next((os.path.join(new, x) for x in os.listdir(new) if os.path.exists(os.path.join(new, x, EXE_NAME))), "")
            if not src:
                raise RuntimeError("Gói cập nhật không đúng định dạng.")
        ps1 = os.path.join(HOME, "apply_update.ps1")
        with open(ps1, "w", encoding="utf-8-sig") as f:
            f.write(apply_script(src, APP_DIR, sys.executable, base))
        subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", ps1],
                         creationflags=0x08000008, close_fds=True)   # DETACHED_PROCESS | CREATE_NO_WINDOW
        UPD.update(state="restarting", progress=1.0)
        threading.Timer(2.0, quit_app).start()
    except Exception as e:
        UPD.update(state="error", error=str(e))

# ---------- Web UI cục bộ ----------
app = Flask(__name__)

@app.get("/")
def index():
    return send_from_directory(RES_DIR, "ui.html")

@app.post("/api/start")
def start():
    jid = uuid.uuid4().hex[:8]
    work = os.path.join(JOBS, jid)
    os.makedirs(work)
    try:
        proj = json.loads(request.form.get("project") or "{}")
    except ValueError:
        return jsonify(error="Dữ liệu dự án không hợp lệ."), 400
    mpath = None
    mf = request.files.get("music")
    if mf and mf.filename:
        mpath = os.path.join(work, "music" + (os.path.splitext(mf.filename)[1] or ".mp3"))
        mf.save(mpath)
    STATE[jid] = {"status": "running", "progress": 0.0, "log": "Đang bắt đầu...", "error": "", "out": ""}
    threading.Thread(target=worker, args=(jid, proj, mpath, request.form.get("cmd", ""), request.form.get("model", "small")), daemon=True).start()
    return jsonify(id=jid)

# ---------- API media ----------
@app.post("/api/media/register")
def media_register():
    try:
        return jsonify(add_media((request.get_json(silent=True) or {}).get("path", "")))
    except Exception as e:
        return jsonify(error=str(e)), 400

@app.post("/api/media/upload")
def media_upload():
    f = request.files.get("file")
    if not f:
        return jsonify(error="Thiếu file."), 400
    d = os.path.join(MEDIA_DIR, uuid.uuid4().hex[:8])
    os.makedirs(d)
    path = os.path.join(d, secure_filename(f.filename) or "video.mp4")
    f.save(path)
    try:
        return jsonify(add_media(path, f.filename))
    except Exception as e:
        shutil.rmtree(d, ignore_errors=True)
        return jsonify(error=str(e)), 400

@app.get("/media/<mid>")
def media_file(mid):
    m = MEDIA.get(mid)
    if not m:
        return "", 404
    return send_file(m["path"], conditional=True, mimetype=mimetypes.guess_type(m["path"])[0] or "video/mp4")

@app.get("/api/media/<mid>/peaks")
def media_peaks(mid):
    m = MEDIA.get(mid)
    if not m:
        return jsonify(p=[]), 404
    with _LOCKS.setdefault(mid, threading.Lock()):
        if m["peaks"] is None:
            m["peaks"] = calc_peaks(m) if m["hasAudio"] else []
    return jsonify(p=m["peaks"])

@app.get("/api/media/<mid>/thumb/<int:i>.jpg")
def media_thumb(mid, i):
    m = MEDIA.get(mid)
    n = max(1, min(request.args.get("n", 40, type=int), 200))
    if not m or not 0 <= i < n:
        return "", 404
    cdir = os.path.join(CACHE, mid)
    os.makedirs(cdir, exist_ok=True)
    f = os.path.join(cdir, f"{n}_{i}.jpg")
    if not os.path.exists(f):
        t = (i + 0.5) * m["dur"] / n
        with _LOCKS.setdefault(mid + "t", threading.Semaphore(3)):
            subprocess.run([FFMPEG, "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", m["path"], "-frames:v", "1", "-vf", "scale=240:-2", "-q:v", "6", f],
                           creationflags=NOWIN, capture_output=True)
    if not os.path.exists(f):
        return "", 404
    r = send_file(f, mimetype="image/jpeg")
    r.headers["Cache-Control"] = "max-age=86400"
    return r

@app.get("/api/job/<jid>")
def job(jid):
    return jsonify(STATE.get(jid, {"status": "error", "error": "Không tìm thấy job"}))

@app.get("/api/file/<jid>")
def get_file(jid):
    return send_file(STATE[jid]["out"], as_attachment=True)

@app.post("/api/open")
def open_out():
    if os.name == "nt":
        os.startfile(OUT)
    return jsonify(ok=True)

@app.post("/api/play/<jid>")
def play_out(jid):
    out = STATE.get(jid, {}).get("out")
    if out and os.name == "nt":
        os.startfile(out)
    return jsonify(ok=True)

@app.get("/api/update")
def update_status():
    return jsonify(UPD)

@app.post("/api/update/check")
def update_check():
    if UPD["state"] not in ("checking", "downloading", "installing", "restarting"):
        threading.Thread(target=check_update, daemon=True).start()
        UPD["state"] = "checking"
    return jsonify(UPD)

@app.post("/api/update/apply")
def update_apply():
    if UPD["state"] != "available":
        return jsonify(error="Không có bản cập nhật để cài."), 400
    if any(j.get("status") == "running" for j in STATE.values()):
        return jsonify(error="Đang xuất video, hãy đợi xong rồi cập nhật."), 409
    if not FROZEN or os.name != "nt":
        return jsonify(error="Chỉ bản .exe trên Windows mới tự cập nhật được."), 400
    threading.Thread(target=do_update, daemon=True).start()
    return jsonify(ok=True)

LAST_PING = [0.0]

@app.get("/api/ping")
def ping():
    LAST_PING[0] = time.time()
    return jsonify(ok=True)

# ---------- Cầu nối với cửa sổ app (hộp thoại Lưu thành...) ----------
class Api:
    def pick_videos(self):
        import webview
        kind = webview.FileDialog.OPEN if hasattr(webview, "FileDialog") else webview.OPEN_DIALOG
        r = webview.windows[0].create_file_dialog(kind, allow_multiple=True,
                                                  file_types=("Video (*.mp4;*.mov;*.mkv;*.avi;*.webm;*.m4v;*.wmv)", "Tất cả (*.*)"))
        out = []
        for p in (r or []):
            try:
                out.append(add_media(p))
            except Exception as e:
                out.append({"error": f"{os.path.basename(p)}: {e}"})
        return out

    def save_as(self, jid):
        import webview
        out = STATE.get(jid, {}).get("out")
        if not out or not os.path.exists(out):
            return False
        kind = webview.FileDialog.SAVE if hasattr(webview, "FileDialog") else webview.SAVE_DIALOG
        r = webview.windows[0].create_file_dialog(kind, save_filename=os.path.basename(out), file_types=("Video MP4 (*.mp4)",))
        if not r:
            return False
        shutil.copy2(out, r if isinstance(r, str) else r[0])
        return True

def watchdog():
    """Chế độ dự phòng (mở bằng trình duyệt): tự thoát khi đóng tab, để không treo ngầm."""
    while True:
        time.sleep(3)
        if LAST_PING[0] and time.time() - LAST_PING[0] > 15:
            os._exit(0)

def main():
    # Bản không console: stdout/stderr = None -> thay bằng file rỗng để thư viện không lỗi
    for n in ("stdout", "stderr"):
        if getattr(sys, n) is None:
            setattr(sys, n, open(os.devnull, "w"))
    logging.getLogger("werkzeug").setLevel(logging.ERROR)

    if REPO and FROZEN:
        UPD["state"] = "checking"
        threading.Thread(target=check_update, daemon=True).start()

    from werkzeug.serving import make_server
    srv = make_server("127.0.0.1", 0, app, threaded=True)   # cổng ngẫu nhiên, không đụng app khác
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}"

    try:
        import webview
        webview.create_window("AI Video Editor", url, width=1440, height=860, min_size=(1000, 640),
                              background_color="#0f0f12", js_api=Api())
        webview.start()          # chặn tới khi đóng cửa sổ
    except Exception:
        # Máy chưa có WebView2 / thiếu pywebview: mở bằng trình duyệt như trước
        webbrowser.open(url)
        threading.Thread(target=watchdog, daemon=True).start()
        while True:
            time.sleep(60)

if __name__ == "__main__":
    main()
