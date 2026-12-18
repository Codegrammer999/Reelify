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
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

import yt_dlp
from flask import Flask, Response, jsonify, render_template_string, request, send_file

app = Flask(__name__)

WORK_DIR = Path(
    os.environ.get("REELIFY_DIR", os.path.join(tempfile.gettempdir(), "reelify"))
).resolve()
WORK_DIR.mkdir(parents=True, exist_ok=True)

# Facebook Reel target spec
WIDTH, HEIGHT, FPS = 1080, 1920, 30
DEFAULT_MAX_SECONDS = (
    90  # conservative; FB currently allows longer, raise in UI if needed
)

X_URL_RE = re.compile(
    r"^https?://(www\.|mobile\.)?(x|twitter)\.com/[^/\s]+/status/\d+", re.I
)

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
        raise RuntimeError(
            p.stderr.strip().splitlines()[-1] if p.stderr.strip() else "command failed"
        )
    return p.stdout


def fmt_bytes(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def duration_of(path):
    try:
        return float(
            run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "csv=p=0",
                    str(path),
                ]
            ).strip()
        )
    except (RuntimeError, ValueError):
        return 0.0


def run_ffmpeg(cmd, total_s, on_progress=None):
    """Run ffmpeg and report (seconds_done, total_seconds, speed) as it encodes."""
    cmd = [
        cmd[0],
        "-nostdin",
        "-loglevel",
        "error",
        "-nostats",
        "-progress",
        "pipe:1",
    ] + cmd[1:]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    speed = ""
    for line in p.stdout:
        k, _, v = line.strip().partition("=")
        if k == "speed":
            speed = v
        elif k == "out_time_us" and v.isdigit() and on_progress:
            on_progress(int(v) / 1e6, total_s, speed)
    err = p.stderr.read().strip()
    if p.wait() != 0:
        raise RuntimeError(err.splitlines()[-1] if err else "ffmpeg failed")


def has_audio(path):
    out = run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a",
            "-show_entries",
            "stream=index",
            "-of",
            "csv=p=0",
            str(path),
        ]
    )
    return bool(out.strip())


def build_filter(mode):
    if mode == "crop":
        return (
            f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,"
            f"crop={WIDTH}:{HEIGHT},fps={FPS},format=yuv420p,setsar=1"
        )
    if mode == "fit":  # black bars
        return (
            f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,"
            f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2:black,fps={FPS},format=yuv420p,setsar=1"
        )
    # default: blurred background, original video centered
    return (
        f"split=2[bg][fg];"
        f"[bg]scale={WIDTH // 10}:{HEIGHT // 10}:force_original_aspect_ratio=increase,"
        f"crop={WIDTH // 10}:{HEIGHT // 10},boxblur=3:2,scale={WIDTH}:{HEIGHT}:flags=bilinear[bgb];"
        f"[fg]scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease[fgs];"
        f"[bgb][fgs]overlay=(W-w)/2:(H-h)/2,fps={FPS},format=yuv420p,setsar=1"
    )


def convert(src, dst, mode="blur", max_seconds=DEFAULT_MAX_SECONDS, on_progress=None):
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(src),
        "-t",
        str(max_seconds),
        "-vf",
        build_filter(mode),
        "-c:v",
        "libx264",
        "-profile:v",
        "high",
        "-preset",
        "veryfast",
        "-threads",
        "2",
        "-crf",
        "20",
        "-maxrate",
        "8M",
        "-bufsize",
        "16M",
        "-pix_fmt",
        "yuv420p",
    ]
    if has_audio(src):
        cmd += ["-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2"]
    else:
        # FB handles silent reels, but add silent track for consistent playback
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(src),
            "-f",
            "lavfi",
            "-i",
            "anullsrc=channel_layout=stereo:sample_rate=48000",
            "-t",
            str(max_seconds),
            "-vf",
            build_filter(mode),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-shortest",
            "-c:v",
            "libx264",
            "-profile:v",
            "high",
            "-preset",
            "veryfast",
            "-threads",
            "2",
            "-crf",
            "20",
            "-maxrate",
            "8M",
            "-bufsize",
            "16M",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
        ]
    cmd += ["-movflags", "+faststart", str(dst)]
    dur = duration_of(src)
    total_s = min(dur, max_seconds) if dur > 0 else 0
    run_ffmpeg(cmd, total_s, on_progress)


def make_download_hook(job):
    def hook(d):
        if d["status"] == "downloading":
            done = d.get("downloaded_bytes") or 0
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            pct = min(99.9, done * 100 / total) if total else None
            msg = f"Downloading... {fmt_bytes(done)}" + (
                f" of {fmt_bytes(total)}" if total else ""
            )
            if d.get("speed"):
                msg += f" at {fmt_bytes(d['speed'])}/s"
            if d.get("eta"):
                msg += f" ({int(d['eta'])}s left)"
            job.update(stage="download", percent=pct, message=msg)
        elif d["status"] == "finished":
            job.update(
                stage="download", percent=100, message="Download finished, preparing..."
            )

    return hook


def download(url, out_dir, job=None):
    opts = {
        "outtmpl": str(out_dir / "source.%(ext)s"),
        "format": "bv*+ba/b",
        "merge_output_format": "mp4",
        "quiet": True,
        "noplaylist": True,
        "progress_hooks": [make_download_hook(job)] if job is not None else [],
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
        job.update(
            status="working",
            stage="queued",
            percent=None,
            message="Waiting for a free slot...",
        )
        with convert_lock:
            job.update(
                stage="download", percent=None, message="Starting download from X..."
            )
            src, info = download(url, out_dir, job)

            def on_progress(done, total, speed):
                pct = min(99.9, done * 100 / total) if total else None
                msg = (
                    f"Converting... {int(done)}s of {int(total)}s"
                    if total
                    else f"Converting... {int(done)}s"
                )
                if speed and speed != "N/A":
                    msg += f" (speed {speed})"
                job.update(stage="convert", percent=pct, message=msg)

            job.update(stage="convert", percent=0, message="Starting conversion...")
            dst = out_dir / "reel.mp4"
            convert(src, dst, mode, max_seconds, on_progress)
            src.unlink(missing_ok=True)
        job.update(
            status="done",
            stage="done",
            percent=100,
            message="Done",
            file=str(dst),
            name=f"reel_{info.get('id', job_id)}.mp4",
        )
    except Exception as e:  # noqa: BLE001
        job.update(status="error", message=str(e))


@app.post("/api/process")
def process():
    data = request.get_json(force=True)
    url = (data.get("url") or "").strip()
    mode = data.get("mode", "blur")
    try:
        max_seconds = max(
            3, min(int(data.get("max_seconds", DEFAULT_MAX_SECONDS)), 180)
        )
    except (TypeError, ValueError):
        max_seconds = DEFAULT_MAX_SECONDS
    if not X_URL_RE.match(url):
        return jsonify(error="Not a valid X/Twitter status URL"), 400
    if mode not in ("blur", "crop", "fit"):
        mode = "blur"
    job_id = uuid.uuid4().hex[:12]
    jobs[job_id] = {
        "status": "queued",
        "stage": "queued",
        "percent": None,
        "message": "Queued",
        "created": time.time(),
    }
    threading.Thread(
        target=worker, args=(job_id, url, mode, max_seconds), daemon=True
    ).start()
    return jsonify(job_id=job_id)


@app.get("/api/status/<job_id>")
def status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify(error="unknown job"), 404
    return jsonify(
        status=job["status"],
        stage=job.get("stage"),
        percent=job.get("percent"),
        message=job["message"],
    )


@app.get("/api/download/<job_id>")
def get_file(job_id):
    job = jobs.get(job_id)
    if not job or job.get("status") != "done":
        return jsonify(error="not ready"), 404
    return send_file(
        job["file"], as_attachment=True, download_name=job["name"], mimetype="video/mp4"
    )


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
#bar{display:none;margin-top:16px;height:10px;border-radius:5px;background:var(--bd);overflow:hidden}
#fill{display:block;height:100%;width:0;background:var(--ac);transition:width .4s}
#fill.ind{width:35%;animation:slide 1.2s infinite ease-in-out}
@keyframes slide{0%{margin-left:-35%}100%{margin-left:100%}}
#step{margin-top:10px;font-size:13px;font-weight:600}
#msg{margin-top:6px;font-size:14px;color:var(--mut);min-height:20px}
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
<div id="bar"><i id="fill"></i></div><div id="step"></div><div id="msg"></div><div id="out"></div>
<p class="s" style="margin-top:20px">Only use videos you own or have permission to repost.</p>
</main>
<script>
const $=id=>document.getElementById(id);
$('go').onclick=async()=>{
  $('out').innerHTML='';$('msg').className='';
  $('go').disabled=true;$('msg').textContent='Starting...';$('step').textContent='';
  $('bar').style.display='block';$('fill').className='ind';$('fill').style.width='';
  try{
    const r=await fetch('/api/process',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({url:$('url').value,mode:$('mode').value,max_seconds:$('max').value})});
    const d=await r.json();
    if(!r.ok) throw new Error(d.error);
    const t=setInterval(async()=>{
      const s=await (await fetch('/api/status/'+d.job_id)).json();
      $('msg').textContent=s.message;
      const steps={queued:'Waiting',download:'Step 1/2: Download',convert:'Step 2/2: Convert',done:'Done'};
      $('step').textContent=(steps[s.stage]||'')+(s.percent!=null?' - '+Math.floor(s.percent)+'%':'');
      if(s.percent==null){$('fill').className='ind';$('fill').style.width='';}
      else{$('fill').className='';$('fill').style.width=s.percent+'%';}
      if(s.status==='done'){clearInterval(t);$('go').disabled=false;
        $('out').innerHTML='<a class="dl" href="/api/download/'+d.job_id+'">Download Reel MP4</a>';}
      if(s.status==='error'){clearInterval(t);$('bar').style.display='none';$('go').disabled=false;$('msg').className='err';}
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
    app.run(
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", 5000)),
        debug=False,
    )
