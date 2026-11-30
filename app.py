import os, sys, re, json, uuid, shutil, subprocess, threading, unicodedata, textwrap, webbrowser, time, logging
from flask import Flask, request, jsonify, send_file, send_from_directory
from werkzeug.utils import secure_filename

FROZEN = getattr(sys, "frozen", False)
APP_DIR = os.path.dirname(sys.executable) if FROZEN else os.path.dirname(os.path.abspath(__file__))
RES_DIR = getattr(sys, "_MEIPASS", APP_DIR)
HOME = os.path.join(os.path.expanduser("~"), "AIVideoEditor")
JOBS, OUT, MODELS = (os.path.join(HOME, d) for d in ("jobs", "output", "models"))
for d in (JOBS, OUT, MODELS):
    os.makedirs(d, exist_ok=True)

def tool(name):
    exe = name + (".exe" if os.name == "nt" else "")
    p = os.path.join(APP_DIR, "bin", exe)
    return p if os.path.exists(p) else (shutil.which(name) or exe)

FFMPEG, FFPROBE = tool("ffmpeg"), tool("ffprobe")
NOWIN = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
STATE = {}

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

def clean_segments(raw, dur):
    out = []
    for s in raw:
        a = max(0.0, float(s["start"]))
        b = min(dur, float(s["end"]))
        sp = max(0.25, min(float(s.get("speed", 1)), 8.0))
        if b - a >= 0.05:
            out.append((a, b, sp))
    out.sort()
    return out

def stage0(job, src, work, dur, has_audio, segs):
    """Ghép các đoạn người dùng đã cắt trên timeline (kèm tốc độ riêng từng đoạn)."""
    if len(segs) == 1 and segs[0][0] <= 0.01 and segs[0][1] >= dur - 0.01 and segs[0][2] == 1:
        return src, dur
    parts, tags = [], ""
    for i, (a, b, sp) in enumerate(segs):
        parts.append(f"[0:v]trim=start={a:.3f}:end={b:.3f},setpts=(PTS-STARTPTS)/{sp}[v{i}]")
        if has_audio:
            parts.append(f"[0:a]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS,{','.join(atempo(sp))}[a{i}]")
            tags += f"[v{i}][a{i}]"
        else:
            tags += f"[v{i}]"
    parts.append(f"{tags}concat=n={len(segs)}:v=1:a={1 if has_audio else 0}[v]" + ("[a]" if has_audio else ""))
    script = os.path.join(work, "fc0.txt")
    open(script, "w", encoding="utf-8").write(";\n".join(parts))
    newdur = sum((b - a) / sp for a, b, sp in segs)
    out = os.path.join(work, "stage0.mp4")
    a = ["-i", src, "-filter_complex_script", script, "-map", "[v]"] + (["-map", "[a]"] if has_audio else ["-an"])
    run(job, a + ["-crf", "18", "-preset", "veryfast"] + H264 + [out], newdur, 0.0, 0.2)
    return out, newdur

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
def final(job, src, work, dur, has_audio, plan, music, out, has_srt):
    vf = []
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

def worker(jid, vpath, mpath, cmd, size, stem, raw_segs=None):
    job = STATE[jid]
    work = os.path.join(JOBS, jid)
    try:
        dur, has_audio = probe(vpath)
        segs = clean_segments(raw_segs, dur) if raw_segs else None
        plan = parse(cmd, bool(mpath))
        if not has_audio:
            plan["silence"] = plan["subs"] = False
        if not plan["summary"] and not segs:
            raise RuntimeError("Chưa hiểu lệnh. Thử: 'thêm phụ đề tiếng Việt, nhạc nền nhẹ, xuất 1080p' hoặc cắt đoạn trên timeline.")
        steps = ([f"ghép {len(segs)} đoạn đã cắt"] if segs else []) + ([plan["summary"]] if plan["summary"] else [])
        summary = ", ".join(steps)
        job["log"] = "Kế hoạch: " + summary
        cur, d0 = vpath, dur
        if segs:
            job["log"] = "Đang cắt ghép các đoạn..."
            cur, d0 = stage0(job, cur, work, d0, has_audio, segs)
        cur, d2 = stage1(job, cur, work, d0, has_audio, plan, 0.2 if segs else 0.0)
        has_srt = False
        if plan["subs"]:
            job["log"] = "Đang nhận diện giọng nói (lần đầu sẽ tải model, hơi lâu)..."
            has_srt = make_srt(job, cur, work, plan["lang"], size, d2, 22 if plan["vertical"] else 42)
        job["log"] = "Đang xuất video..."
        out = os.path.join(OUT, f"{stem}_edited_{jid}.mp4")
        final(job, cur, work, d2, has_audio, plan, mpath if plan["music"] else None, out, has_srt)
        job.update(status="done", progress=1.0, out=out, log="Xong! " + summary)
    except Exception as e:
        job.update(status="error", error=str(e))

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
    f = request.files["video"]
    ext = os.path.splitext(f.filename)[1] or ".mp4"
    vpath = os.path.join(work, "input" + ext)
    f.save(vpath)
    mpath = None
    mf = request.files.get("music")
    if mf and mf.filename:
        mpath = os.path.join(work, "music" + (os.path.splitext(mf.filename)[1] or ".mp3"))
        mf.save(mpath)
    stem = secure_filename(os.path.splitext(f.filename)[0]) or "video"
    raw_segs = None
    if request.form.get("segments"):
        try:
            raw_segs = json.loads(request.form["segments"])
        except ValueError:
            raw_segs = None
    STATE[jid] = {"status": "running", "progress": 0.0, "log": "Đang bắt đầu...", "error": "", "out": ""}
    threading.Thread(target=worker, args=(jid, vpath, mpath, request.form.get("cmd", ""), request.form.get("model", "small"), stem, raw_segs), daemon=True).start()
    return jsonify(id=jid)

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

LAST_PING = [0.0]

@app.get("/api/ping")
def ping():
    LAST_PING[0] = time.time()
    return jsonify(ok=True)

# ---------- Cầu nối với cửa sổ app (hộp thoại Lưu thành...) ----------
class Api:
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
