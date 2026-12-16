"""
Reelify: X video link -> Facebook Reel-ready MP4.

Local:   python app.py  -> http://localhost:5000   (needs ffmpeg on PATH)
Render:  deploy via the included Dockerfile (see README notes in chat)

Env vars:
  APP_PASSWORD     HTTP basic-auth password (user: anything). SET THIS when public.
  YTDLP_COOKIES    optional Netscape-format cookies text, if X blocks the server IP
  PORT             set automatically by Render
"""
import os
import re
import subprocess
import shutil
import threading
import time
import uuid
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_file, render_template_string
import yt_dlp

app = Flask(__name__)

WORK_DIR = Path(os.environ.get("REELIFY_DIR", "/tmp/reelify")).resolve()
WORK_DIR.mkdir(parents=True, exist_ok=True)

# Facebook Reel target spec
WIDTH, HEIGHT, FPS = 1080, 1920, 30
DEFAULT_MAX_SECONDS = 90  # conservative; FB currently allows longer, raise in UI if needed

X_URL_RE = re.compile(r"^https?://(www\.|mobile\.)?(x|twitter)\.com/[^/\s]+/status/\d+", re.I)

jobs = {}  # job_id -> {status, message, file, name, created}
convert_lock = threading.Semaphore(1)  # free tier = 512MB RAM: one conversion at a time
JOB_TTL = 30 * 60
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")

COOKIES_FILE = None
if os.environ.get("YTDLP_COOKIES"):
    COOKIES_FILE = WORK_DIR / "cookies.txt"
    COOKIES_FILE.write_text(os.environ["YTDLP_COOKIES"])


@app.before_request
def require_auth():
    if not APP_PASSWORD or request.path == "/healthz":
        return None
    a = request.authorization
    if a and a.password == APP_PASSWORD:
        return None
    return Response("Auth required", 401, {"WWW-Authenticate": 'Basic realm="Reelify"'})


def cleanup_loop():
    while True:
        time.sleep(300)
        now = time.time()
        for jid, j in list(jobs.items()):
            if now - j.get("created", now) > JOB_TTL:
                shutil.rmtree(WORK_DIR / jid, ignore_errors=True)
                jobs.pop(jid, None)


threading.Thread(target=cleanup_loop, daemon=True).start()


def run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip().splitlines()[-1] if p.stderr.strip() else "command failed")
    return p.stdout


def has_audio(path):
    out = run(["ffprobe", "-v", "error", "-select_streams", "a",
               "-show_entries", "stream=index", "-of", "csv=p=0", str(path)])
    return bool(out.strip())


def build_filter(mode):
    if mode == "crop":
        return (f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,"
                f"crop={WIDTH}:{HEIGHT},fps={FPS},format=yuv420p,setsar=1")
    if mode == "fit":  # black bars
        return (f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,"
                f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2:black,fps={FPS},format=yuv420p,setsar=1")
    # default: blurred background, original video centered
    return (f"split=2[bg][fg];"
            f"[bg]scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,"
            f"crop={WIDTH}:{HEIGHT},boxblur=30:5[bgb];"
            f"[fg]scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease[fgs];"
            f"[bgb][fgs]overlay=(W-w)/2:(H-h)/2,fps={FPS},format=yuv420p,setsar=1")


def convert(src, dst, mode="blur", max_seconds=DEFAULT_MAX_SECONDS):
    cmd = ["ffmpeg", "-y", "-i", str(src), "-t", str(max_seconds),
           "-vf", build_filter(mode),
           "-c:v", "libx264", "-profile:v", "high", "-preset", "veryfast", "-threads", "2", "-crf", "20",
           "-maxrate", "8M", "-bufsize", "16M", "-pix_fmt", "yuv420p"]
    if has_audio(src):
        cmd += ["-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2"]
    else:
        # FB handles silent reels, but add silent track for consistent playback
        cmd = ["ffmpeg", "-y", "-i", str(src), "-f", "lavfi", "-i",
               "anullsrc=channel_layout=stereo:sample_rate=48000", "-t", str(max_seconds),
               "-vf", build_filter(mode), "-map", "0:v:0", "-map", "1:a:0", "-shortest",
               "-c:v", "libx264", "-profile:v", "high", "-preset", "veryfast", "-threads", "2", "-crf", "20",
               "-maxrate", "8M", "-bufsize", "16M", "-pix_fmt", "yuv420p",
               "-c:a", "aac", "-b:a", "128k"]
    cmd += ["-movflags", "+faststart", str(dst)]
    run(cmd)


def download(url, out_dir):
    opts = {
        "outtmpl": str(out_dir / "source.%(ext)s"),
        "format": "bv*+ba/b",
        "merge_output_format": "mp4",
        "quiet": True,
        "noplaylist": True,
    }
    if COOKIES_FILE:
        opts["cookiefile"] = str(COOKIES_FILE)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        src = Path(ydl.prepare_filename(info))
        if not src.exists():
            src = src.with_suffix(".mp4")
        return src, info


def worker(job_id, url, mode, max_seconds):
    job = jobs[job_id]
    out_dir = WORK_DIR / job_id
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        job.update(status="working", message="Waiting for a free slot...")
        with convert_lock:
            job.update(message="Downloading from X...")
            src, info = download(url, out_dir)
            job.update(message="Converting to Reel format (can take a minute or two on free tier)...")
            dst = out_dir / "reel.mp4"
            convert(src, dst, mode, max_seconds)
            src.unlink(missing_ok=True)
        job.update(status="done", message="Done", file=str(dst),
                   name=f"reel_{info.get('id', job_id)}.mp4")
    except Exception as e:  # noqa: BLE001
        job.update(status="error", message=str(e))


@app.post("/api/process")
def process():
    data = request.get_json(force=True)
    url = (data.get("url") or "").strip()
    mode = data.get("mode", "blur")
    try:
        max_seconds = max(3, min(int(data.get("max_seconds", DEFAULT_MAX_SECONDS)), 180))
    except (TypeError, ValueError):
        max_seconds = DEFAULT_MAX_SECONDS
    if not X_URL_RE.match(url):
        return jsonify(error="Not a valid X/Twitter status URL"), 400
    if mode not in ("blur", "crop", "fit"):
        mode = "blur"
    job_id = uuid.uuid4().hex[:12]
    jobs[job_id] = {"status": "queued", "message": "Queued", "created": time.time()}
    threading.Thread(target=worker, args=(job_id, url, mode, max_seconds), daemon=True).start()
    return jsonify(job_id=job_id)


@app.get("/api/status/<job_id>")
def status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify(error="unknown job"), 404
    return jsonify(status=job["status"], message=job["message"])


@app.get("/api/download/<job_id>")
def get_file(job_id):
    job = jobs.get(job_id)
    if not job or job.get("status") != "done":
        return jsonify(error="not ready"), 404
    return send_file(job["file"], as_attachment=True, download_name=job["name"], mimetype="video/mp4")


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Reelify</title>
<style>
:root{--bg:#fff;--fg:#111;--mut:#666;--card:#f5f5f7;--bd:#ddd;--ac:#1877f2}
@media (prefers-color-scheme:dark){:root{--bg:#0e0f11;--fg:#eee;--mut:#999;--card:#18191c;--bd:#2c2e33}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,sans-serif;display:grid;place-items:center;min-height:100vh;padding:16px}
main{width:100%;max-width:480px;background:var(--card);border:1px solid var(--bd);border-radius:14px;padding:24px}
h1{margin:0 0 4px;font-size:22px}p.s{margin:0 0 20px;color:var(--mut);font-size:14px}
label{display:block;font-size:13px;color:var(--mut);margin:14px 0 6px}
input,select{width:100%;padding:11px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg);font:inherit}
button{margin-top:20px;width:100%;padding:12px;border:0;border-radius:8px;background:var(--ac);color:#fff;font:inherit;font-weight:600;cursor:pointer}
button:disabled{opacity:.5;cursor:default}
#msg{margin-top:16px;font-size:14px;color:var(--mut);min-height:20px}
#msg.err{color:#d33}
a.dl{display:block;margin-top:12px;text-align:center;padding:12px;border-radius:8px;border:1px solid var(--ac);color:var(--ac);text-decoration:none;font-weight:600}
</style></head><body><main>
<h1>Reelify</h1><p class="s">X video link &rarr; Facebook Reel (1080&times;1920, 9:16, H.264/AAC)</p>
<label for="url">X post URL</label>
<input id="url" placeholder="https://x.com/user/status/123..." autocomplete="off">
<label for="mode">Framing</label>
<select id="mode">
<option value="blur">Blurred background (keeps full frame)</option>
<option value="crop">Crop to fill</option>
<option value="fit">Black bars</option>
</select>
<label for="max">Max length (seconds)</label>
<input id="max" type="number" min="3" max="180" value="90">
<button id="go">Convert</button>
<div id="msg"></div><div id="out"></div>
<p class="s" style="margin-top:20px">Only use videos you own or have permission to repost.</p>
</main>
<script>
const $=id=>document.getElementById(id);
$('go').onclick=async()=>{
  $('out').innerHTML='';$('msg').className='';
  $('go').disabled=true;$('msg').textContent='Starting...';
  try{
    const r=await fetch('/api/process',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({url:$('url').value,mode:$('mode').value,max_seconds:$('max').value})});
    const d=await r.json();
    if(!r.ok) throw new Error(d.error);
    const t=setInterval(async()=>{
      const s=await (await fetch('/api/status/'+d.job_id)).json();
      $('msg').textContent=s.message;
      if(s.status==='done'){clearInterval(t);$('go').disabled=false;
        $('out').innerHTML='<a class="dl" href="/api/download/'+d.job_id+'">Download Reel MP4</a>';}
      if(s.status==='error'){clearInterval(t);$('go').disabled=false;$('msg').className='err';}
    },1500);
  }catch(e){$('msg').textContent=e.message;$('msg').className='err';$('go').disabled=false;}
};
</script></body></html>"""


@app.get("/healthz")
def healthz():
    return "ok"


@app.get("/")
def index():
    return render_template_string(PAGE)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
