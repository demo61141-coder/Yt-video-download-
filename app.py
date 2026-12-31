"""YouTube ভিডিও ডাউনলোডার ও স্প্লিটার — সুপার-ফাস্ট ভার্সন (Streamlit + yt-dlp + ffmpeg)।"""

import io
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from urllib.parse import urlparse

import requests
import streamlit as st

WORKDIR = Path("/tmp/yt-downloader-app")
WORKDIR.mkdir(parents=True, exist_ok=True)
COOKIES_FILE = WORKDIR / "yt_cookies.txt"
DENO_BIN = WORKDIR / "deno"
OUT_DIR = WORKDIR / "downloads"
OUT_DIR.mkdir(parents=True, exist_ok=True)
RAW_DIR = WORKDIR / "raw"
RAW_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = WORKDIR / "dl_state.json"
LOG_FILE = WORKDIR / "dl.log"
RUNNER_FILE = WORKDIR / "dl_runner.py"
JOB_FILE = WORKDIR / "dl_job.json"

QUALITIES = {
    "240p (সবচেয়ে ছোট ফাইল)": "240",
    "360p (মিডিয়াম)": "360",
    "720p (HD)": "720",
    "1080p (Full HD)": "1080",
    "শুধু অডিও (MP3)": "audio",
}


# ---------- background runner script ----------

RUNNER_CODE = r'''
import json
import shutil
import subprocess
import sys
from pathlib import Path

job = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
raw_dir = Path(job["raw_dir"])
out_dir = Path(job["out_dir"])
base_name = job["base_name"]
quality_code = job["quality_code"]
start_sec = job.get("start_sec")
end_sec = job.get("end_sec")

for d in (raw_dir, out_dir):
    for f in d.glob("*"):
        try:
            f.unlink()
        except Exception:
            pass

raw_tmpl = str(raw_dir / "source.%(ext)s")
yt_cmd = [
    "yt-dlp", "--no-playlist", "--force-ipv4", "--newline",
    "-N", "4",
    "--js-runtimes", f"deno:{job['deno']}",
    "--remote-components", "ejs:github",
    "-o", raw_tmpl,
]
if job.get("cookies") and Path(job["cookies"]).exists():
    yt_cmd += ["--cookies", job["cookies"]]

if quality_code == "audio":
    yt_cmd += ["-f", "bestaudio/best", "-x", "--audio-format", "mp3", "--audio-quality", "192K"]
else:
    h = int(quality_code)
    yt_cmd += [
        "-f",
        f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]/"
        f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/best",
        "--merge-output-format", "mp4",
    ]

yt_cmd.append(job["url"])

print("=== ধাপ ১/২: ফুল স্পিডে ভিডিও ডাউনলোড হচ্ছে ===", flush=True)
res = subprocess.run(yt_cmd)
if res.returncode != 0:
    print("ERROR: yt-dlp ডাউনলোড ব্যর্থ হয়েছে।", flush=True)
    sys.exit(res.returncode)

raw_files = sorted(
    [p for p in raw_dir.glob("source.*") if not p.name.endswith((".part", ".ytdl"))],
    key=lambda p: p.stat().st_size,
    reverse=True,
)
if not raw_files:
    print("ERROR: ডাউনলোড করা ফাইল পাওয়া যায়নি।", flush=True)
    sys.exit(1)

src_file = raw_files[0]
ext = src_file.suffix or (".mp3" if quality_code == "audio" else ".mp4")
final_file = out_dir / f"{base_name}{ext}"

if start_sec is not None or end_sec is not None:
    print("=== ধাপ ২/২: ২ সেকেন্ডে ভিডিও কাটা হচ্ছে (Copy Mode) ===", flush=True)
    ff_cmd = ["ffmpeg", "-hide_banner", "-y", "-loglevel", "warning"]
    if start_sec is not None and start_sec > 0:
        ff_cmd += ["-ss", f"{start_sec:.2f}"]
    ff_cmd += ["-i", str(src_file)]
    if end_sec is not None:
        dur = max(1.0, end_sec - (start_sec or 0.0))
        ff_cmd += ["-t", f"{dur:.2f}"]
    ff_cmd += ["-c", "copy", "-avoid_negative_ts", "make_zero"]
    if ext.lower() == ".mp4":
        ff_cmd += ["-movflags", "+faststart"]
    ff_cmd.append(str(final_file))

    ff_res = subprocess.run(ff_cmd)
    try:
        src_file.unlink()
    except Exception:
        pass
    if ff_res.returncode != 0:
        print("ERROR: ভিডিও কাটতে সমস্যা হয়েছে।", flush=True)
        sys.exit(ff_res.returncode)
else:
    shutil.move(str(src_file), str(final_file))

print(f"=== সম্পন্ন! ফাইল তৈরি: {final_file.name} ===", flush=True)
'''


# ---------- helpers ----------

def ensure_deno() -> Path:
    if DENO_BIN.exists():
        return DENO_BIN
    url = "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-unknown-linux-gnu.zip"
    r = requests.get(url, timeout=120)
    r.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        zf.extract("deno", WORKDIR)
    DENO_BIN.chmod(DENO_BIN.stat().st_mode | stat.S_IEXEC)
    return DENO_BIN


def is_youtube_url(url: str) -> bool:
    host = (urlparse(url.strip()).hostname or "").lower()
    return host in (
        "youtu.be",
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
    )


def fmt_time(sec: float) -> str:
    sec = max(0, int(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def safe_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]+', "", name).strip()
    return (cleaned[:60] or "youtube_video").strip()


def read_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def running_pid():
    pid = read_state().get("pid")
    if not pid:
        return None
    try:
        done, _ = os.waitpid(pid, os.WNOHANG)
        if done == pid:
            return None
    except (ChildProcessError, OSError):
        pass
    try:
        pstat = Path(f"/proc/{pid}/stat").read_text()
        if pstat.rsplit(")", 1)[-1].split()[0] == "Z":
            return None
    except Exception:
        pass
    try:
        os.kill(pid, 0)
        return pid
    except (ProcessLookupError, PermissionError, OSError):
        return None


def stop_download():
    pid = running_pid()
    if not pid:
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except Exception:
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
    time.sleep(0.5)
    if running_pid():
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except Exception:
            pass


def clear_old_downloads():
    for d in (OUT_DIR, RAW_DIR):
        for f in d.glob("*"):
            try:
                f.unlink()
            except Exception:
                pass


def find_ready_file() -> Path | None:
    files = [
        p for p in OUT_DIR.glob("*")
        if p.is_file() and not p.name.endswith((".part", ".ytdl", ".temp")) and p.stat().st_size > 10_000
    ]
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_mtime)


def probe_youtube(url: str, cookies_path: Path | None = None) -> dict:
    deno = ensure_deno()
    cmd = [
        "yt-dlp", "--no-playlist", "--force-ipv4",
        "--js-runtimes", f"deno:{deno}",
        "--remote-components", "ejs:github",
        "--ignore-no-formats-error",
        "--print", "%(title)s",
        "--print", "%(duration)s",
        "--print", "%(thumbnail)s",
        "--skip-download",
    ]
    if cookies_path and cookies_path.exists():
        cmd += ["--cookies", str(cookies_path)]
    cmd.append(url.strip())

    res = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip().splitlines()
        msg = err[-1] if err else "লিংক লোড করা যায়নি।"
        raise ValueError(f"YouTube লিংক লোড হয়নি: {msg}\n(বট ব্লক এলে নিচে Cookies পেস্ট করুন)")

    lines = [l.strip() for l in res.stdout.strip().splitlines() if l.strip()]
    title = lines[0] if len(lines) >= 1 else "YouTube Video"
    try:
        duration = float(lines[1]) if len(lines) >= 2 else 0.0
    except ValueError:
        duration = 0.0
    thumb = lines[2] if len(lines) >= 3 and lines[2].startswith("http") else ""
    return {"title": title, "duration": duration, "thumbnail": thumb}


def start_fast_download(
    url: str,
    quality_code: str,
    start_sec: float | None,
    end_sec: float | None,
    title: str,
    part_tag: str,
    cookies_path: Path | None = None,
):
    if running_pid():
        raise RuntimeError("একটি ডাউনলোড ইতিমধ্যে চলছে — আগে সেটি শেষ হতে দিন বা বাতিল করুন।")

    deno = ensure_deno()
    base_name = f"{safe_filename(title)}_{part_tag}_{quality_code}"

    RUNNER_FILE.write_text(RUNNER_CODE, encoding="utf-8")
    JOB_FILE.write_text(json.dumps({
        "url": url.strip(),
        "quality_code": quality_code,
        "start_sec": start_sec,
        "end_sec": end_sec,
        "base_name": base_name,
        "raw_dir": str(RAW_DIR),
        "out_dir": str(OUT_DIR),
        "deno": str(deno),
        "cookies": str(cookies_path) if (cookies_path and cookies_path.exists()) else "",
    }), encoding="utf-8")

    log = open(LOG_FILE, "wb")
    proc = subprocess.Popen(
        [sys.executable, str(RUNNER_FILE), str(JOB_FILE)],
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    STATE_FILE.write_text(json.dumps({
        "pid": proc.pid,
        "started_at": time.time(),
        "label": f"{title[:45]} ({part_tag}, {quality_code})",
    }), encoding="utf-8")


# ---------- UI ----------

st.set_page_config(page_title="YouTube ডাউনলোডার (সুপার-ফাস্ট)", page_icon="⚡")
st.title("⚡ YouTube ডাউনলোডার ও স্প্লিটার")
st.caption("ফুল স্পিডে ডাউনলোড এবং ২ সেকেন্ডে অর্ধেক কাটার সুবিধা।")

pid = running_pid()
state = read_state()

if pid:
    elapsed = int(time.time() - state.get("started_at", time.time()))
    st.info(f"⏳ ডাউনলোড ও প্রসেস চলছে: **{state.get('label', '')}** ({elapsed // 60} মি. {elapsed % 60} সে.)")
    c1, c2 = st.columns(2)
    if c1.button("↻ অবস্থা দেখুন", type="primary"):
        st.rerun()
    if c2.button("⏹ বাতিল করুন"):
        stop_download()
        st.rerun()

    if LOG_FILE.exists() and LOG_FILE.stat().st_size:
        tail = LOG_FILE.read_bytes()[-2000:].decode("utf-8", "replace")
        st.code(tail)
    st.stop()

ready_file = find_ready_file()
if ready_file:
    size_mb = ready_file.stat().st_size / (1024 * 1024)
    st.success(f"✅ ডাউনলোডের জন্য ফাইল তৈরি: `{ready_file.name}` ({size_mb:.1f} MB)")
    mime = "audio/mpeg" if ready_file.suffix.lower() == ".mp3" else "video/mp4"
    dl_col, del_col = st.columns([2, 1])
    with open(ready_file, "rb") as f:
        dl_col.download_button(
            label=f"⬇️ ফোনে সেভ করুন ({size_mb:.1f} MB)",
            data=f,
            file_name=ready_file.name,
            mime=mime,
            type="primary",
        )
    if del_col.button("🗑️ ফাইল মুছুন"):
        clear_old_downloads()
        st.rerun()
    st.markdown("---")

with st.expander("YouTube Cookies (বট ব্লক বা 403 এরর এলে)"):
    raw_cookie = st.text_area(
        "ব্রাউজার থেকে Copy করা Cookies এখানে Paste করুন",
        placeholder="__Secure-YNID=...; GPS=1; ...",
        height=85,
    )
    if st.button("💾 Cookies সেভ করুন") and raw_cookie.strip():
        lines = ["# Netscape HTTP Cookie File"]
        for part in raw_cookie.strip().split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                if k:
                    lines.append(f".youtube.com\tTRUE\t/\tTRUE\t2147483647\t{k}\t{v}")
        COOKIES_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
        st.success("✅ Cookies সেভ হয়েছে!")

    up_cookie = st.file_uploader("অথবা cookies.txt আপলোড করুন", type=["txt"])
    if up_cookie is not None:
        COOKIES_FILE.write_bytes(up_cookie.getvalue())
        st.success("✅ cookies.txt লোড হয়েছে।")

    if COOKIES_FILE.exists():
        st.info("Cookies সেট করা আছে।")
        if st.button("🗑️ Cookies মুছুন"):
            COOKIES_FILE.unlink(missing_ok=True)
            st.rerun()

url = st.text_input("১) YouTube ভিডিওর লিংক পেস্ট করুন")

if st.button("🔍 ভিডিও লোড করুন", type="primary") and url:
    if not is_youtube_url(url):
        st.error("সঠিক YouTube লিংক দিন।")
    else:
        try:
            with st.spinner("ভিডিওর তথ্য লোড হচ্ছে…"):
                info = probe_youtube(url, COOKIES_FILE if COOKIES_FILE.exists() else None)
            st.session_state["yt_url"] = url.strip()
            st.session_state["yt_info"] = info
        except Exception as e:
            st.error(str(e))

info = st.session_state.get("yt_info")
yt_url = st.session_state.get("yt_url")

if info and yt_url:
    st.markdown("---")
    c1, c2 = st.columns([1, 2])
    if info.get("thumbnail"):
        c1.image(info["thumbnail"], use_container_width=True)
    dur = float(info.get("duration") or 0)
    mid = dur / 2.0
    c2.subheader(info["title"])
    c2.write(f"⏱️ মোট সময়: **{fmt_time(dur)}** (অর্ধেক: **{fmt_time(mid)}**)")

    st.markdown("---")
    quality_label = st.selectbox("২) কোয়ালিটি বেছে নিন", list(QUALITIES.keys()), index=1)
    quality_code = QUALITIES[quality_label]

    part_mode = st.radio(
        "৩) কতটুকু ডাউনলোড করবেন?",
        [
            "পুরো ভিডিও (Full)",
            f"১ম অর্ধেক (00:00 – {fmt_time(mid)})",
            f"২য় অর্ধেক ({fmt_time(mid)} – {fmt_time(dur)})",
            "নিজের মতো সময় (Custom)",
        ],
    )

    start_sec, end_sec, part_tag = None, None, "full"
    if part_mode.startswith("১ম অর্ধেক") and dur > 0:
        start_sec, end_sec, part_tag = 0.0, mid, "part1"
    elif part_mode.startswith("২য় অর্ধেক") and dur > 0:
        start_sec, end_sec, part_tag = mid, dur, "part2"
    elif part_mode.startswith("নিজের মতো"):
        col_s, col_e = st.columns(2)
        s_min = col_s.number_input("শুরু (মিনিট)", min_value=0.0, max_value=max(1.0, dur / 60.0), value=0.0, step=1.0)
        e_min = col_e.number_input("শেষ (মিনিট)", min_value=0.5, max_value=max(1.0, dur / 60.0), value=max(1.0, min(10.0, dur / 60.0)), step=1.0)
        start_sec = s_min * 60.0
        end_sec = e_min * 60.0
        part_tag = f"{int(s_min)}m_to_{int(e_min)}m"

    if st.button("⚡ ডাউনলোডের জন্য ফাইল তৈরি করুন", type="primary"):
        if start_sec is not None and end_sec is not None and end_sec <= start_sec:
            st.error("শেষের সময় শুরুর সময়ের চেয়ে বড় হতে হবে।")
        else:
            try:
                start_fast_download(
                    yt_url,
                    quality_code,
                    start_sec,
                    end_sec,
                    info["title"],
                    part_tag,
                    cookies_path=COOKIES_FILE if COOKIES_FILE.exists() else None,
                )
                time.sleep(1)
                st.rerun()
            except Exception as e:
                st.error(str(e))

if LOG_FILE.exists() and LOG_FILE.stat().st_size:
    with st.expander("শেষ ডাউনলোড লগ দেখুন"):
        tail = LOG_FILE.read_bytes()[-3000:].decode("utf-8", "replace")
        st.code(tail)
