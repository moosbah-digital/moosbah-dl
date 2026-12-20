import os, re, glob, shutil, subprocess, tempfile, threading

import requests
import yt_dlp
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

app = FastAPI(title="MoOsbah DL")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

BASE_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "nocheckcertificate": True,
    "socket_timeout": 30,
    "retries": 3,
    "geo_bypass": True,
    "http_headers": {"User-Agent": UA},
}

LOCK = threading.Semaphore(2)

# ---- YouTube direct fallback (datacenter IPs are refused by the web clients) ----
INNERTUBE = "https://www.youtube.com/youtubei/v1/player?prettyPrint=false"
VR_UA = ("com.google.android.apps.youtube.vr.oculus/1.60.19 (Linux; U; Android 12; "
         "en_US; Quest 3 Build/SQ3A.220605.009.A1) gzip")
VR_CTX = {"client": {
    "clientName": "ANDROID_VR", "clientVersion": "1.60.19",
    "deviceMake": "Oculus", "deviceModel": "Quest 3",
    "androidSdkVersion": 32, "osName": "Android", "osVersion": "12",
    "hl": "en", "gl": "US",
}}


def yt_id(url):
    m = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/|/live/)([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else None


PROXY = os.environ.get("YT_PROXY", "https://moosbah-dl.pages.dev")


def yt_player(video_id):
    d = None
    try:
        r = requests.get(f"{PROXY}/api/yt/player", params={"v": video_id}, timeout=40)
        r.raise_for_status()
        d = r.json()
    except Exception:
        r = requests.post(INNERTUBE, json={"videoId": video_id, "context": VR_CTX},
                          headers={"User-Agent": VR_UA, "Content-Type": "application/json"},
                          timeout=40)
        r.raise_for_status()
        d = r.json()
    st = (d.get("playabilityStatus") or {}).get("status")
    if st != "OK":
        raise RuntimeError((d.get("playabilityStatus") or {}).get("reason") or "YouTube refused the request")
    sd = d.get("streamingData") or {}
    return d, sd.get("formats") or [], sd.get("adaptiveFormats") or []


def yt_info(url):
    vid = yt_id(url)
    if not vid:
        raise RuntimeError("لينك يوتيوب مش مفهوم")
    d, muxed, adaptive = yt_player(vid)
    vd = d.get("videoDetails") or {}
    heights = sorted({int(f.get("height") or 0) for f in adaptive + muxed if f.get("height")}, reverse=True)
    return {
        "title": vd.get("title") or "video",
        "duration": int(vd.get("lengthSeconds") or 0) or None,
        "thumbnail": (vd.get("thumbnail", {}).get("thumbnails") or [{}])[-1].get("url"),
        "uploader": vd.get("author"),
        "extractor": "YouTube",
        "webpage_url": url,
        "heights": heights[:8],
        "has_audio_only": True,
    }


def _fetch(url, path):
    if "googlevideo.com" in url:
        url = f"{PROXY}/api/yt/px?u=" + requests.utils.quote(url, safe="")
    with requests.get(url, stream=True, timeout=300, headers={"User-Agent": VR_UA}) as r:
        r.raise_for_status()
        with open(path, "wb") as fh:
            for chunk in r.iter_content(1 << 18):
                fh.write(chunk)
    return path


def yt_download(url, height, workdir, audio_only=False):
    vid = yt_id(url)
    if not vid:
        raise RuntimeError("لينك يوتيوب مش مفهوم")
    d, muxed, adaptive = yt_player(vid)
    title = (d.get("videoDetails") or {}).get("title") or "video"

    def pick(streams, kind):
        if kind == "muxed":
            c = [f for f in streams if f.get("audioQuality") and int(f.get("height") or 0) <= height]
            c.sort(key=lambda f: int(f.get("height") or 0), reverse=True)
            return c[0] if c else None
        if kind == "video":
            c = [f for f in adaptive if f.get("mimeType", "").startswith("video/mp4")
                 and int(f.get("height") or 0) <= height]
            c.sort(key=lambda f: (int(f.get("height") or 0), int(f.get("bitrate") or 0)), reverse=True)
            return c[0] if c else None
        c = [f for f in adaptive if f.get("mimeType", "").startswith("audio/mp4")]
        c.sort(key=lambda f: int(f.get("bitrate") or 0), reverse=True)
        return c[0] if c else None

    if audio_only:
        a = pick(adaptive, "audio")
        if not a:
            raise RuntimeError("مفيش صوت متاح")
        src = _fetch(a["url"], os.path.join(workdir, "a.m4a"))
        out = os.path.join(workdir, "media.mp3")
        subprocess.run(["ffmpeg", "-y", "-i", src, "-vn", "-b:a", "192k", out],
                       check=True, capture_output=True, timeout=300)
        return out, title

    m = pick(muxed, "muxed")
    if m and int(m.get("height") or 0) >= min(height, 720):
        return _fetch(m["url"], os.path.join(workdir, "media.mp4")), title

    v, a = pick(adaptive, "video"), pick(adaptive, "audio")
    if v and a:
        vp = _fetch(v["url"], os.path.join(workdir, "v.mp4"))
        ap = _fetch(a["url"], os.path.join(workdir, "a.m4a"))
        out = os.path.join(workdir, "media.mp4")
        subprocess.run(["ffmpeg", "-y", "-i", vp, "-i", ap, "-c", "copy", "-movflags", "+faststart", out],
                       check=True, capture_output=True, timeout=600)
        return out, title
    if m:
        return _fetch(m["url"], os.path.join(workdir, "media.mp4")), title
    raise RuntimeError("مفيش جودة متاحة للفيديو ده")


def safe_name(name, ext):
    name = re.sub(r"[\\/:*?\"<>|\r\n\t]+", " ", (name or "video")).strip()
    name = re.sub(r"\s+", " ", name)[:90] or "video"
    return f"{name}.{ext}"


def short_err(e):
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e)).replace("ERROR: ", "").strip()
    low = msg.lower()
    if "login" in low or "cookies" in low or "empty media response" in low:
        return "الموقع ده بيطلب تسجيل دخول لتحميل الفيديو"
    if "private" in low:
        return "الفيديو خاص مش متاح"
    if "not available" in low or "unavailable" in low:
        return "الفيديو مش متاح أو محذوف"
    if "unsupported url" in low:
        return "الموقع ده مش مدعوم"
    if "timed out" in low or "timeout" in low:
        return "الموقع اتأخر في الرد، جرب تاني"
    return msg.split("\n")[0][:180]


def tiktok_fallback(url, workdir):
    r = requests.post("https://www.tikwm.com/api/", data={"url": url, "hd": 1},
                      timeout=40, headers={"User-Agent": UA})
    j = r.json()
    if j.get("code") != 0:
        return None
    d = j.get("data") or {}
    play = d.get("hdplay") or d.get("play")
    if not play:
        return None
    if play.startswith("/"):
        play = "https://www.tikwm.com" + play
    path = os.path.join(workdir, "tiktok.mp4")
    with requests.get(play, stream=True, timeout=180, headers={"User-Agent": UA}) as rr:
        rr.raise_for_status()
        with open(path, "wb") as fh:
            for chunk in rr.iter_content(1 << 16):
                fh.write(chunk)
    return path, d.get("title") or "tiktok"


class InfoReq(BaseModel):
    url: str


@app.get("/")
def root():
    return {"service": "moosbah-dl", "status": "ok"}


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/api/info")
def api_info(req: InfoReq):
    url = (req.url or "").strip()
    if not re.match(r"^https?://", url):
        raise HTTPException(status_code=400, detail="اللينك مش صحيح")
    yt_err = ""
    if "youtu" in url:
        try:
            return yt_info(url)
        except Exception as e:
            yt_err = ("innertube: " + str(e))[:200]
    try:
        with yt_dlp.YoutubeDL({**BASE_OPTS, "skip_download": True}) as ydl:
            d = ydl.extract_info(url, download=False)
    except Exception as e:
        msg = short_err(e)
        if yt_err:
            msg = msg + " || " + yt_err
        raise HTTPException(status_code=422, detail=msg)
    heights = {int(f["height"]) for f in (d.get("formats") or [])
               if f.get("height") and f.get("vcodec") not in (None, "none")}
    return {
        "title": d.get("title") or "video",
        "duration": d.get("duration"),
        "thumbnail": d.get("thumbnail"),
        "uploader": d.get("uploader") or d.get("channel"),
        "extractor": d.get("extractor_key"),
        "webpage_url": d.get("webpage_url") or url,
        "heights": sorted(heights, reverse=True)[:8],
        "has_audio_only": True,
    }


@app.get("/api/download")
def api_download(url: str = Query(...), q: str = Query("720")):
    url = url.strip()
    if not re.match(r"^https?://", url):
        raise HTTPException(status_code=400, detail="اللينك مش صحيح")

    workdir = tempfile.mkdtemp(prefix="dl-", dir="/tmp")
    audio_only = q == "audio"
    height = 1080
    if q.isdigit():
        height = max(144, min(int(q), 2160))

    try:
        got_path, title = None, "video"
        if "youtu" in url:
            with LOCK:
                try:
                    got_path, title = yt_download(url, height, workdir, audio_only)
                except Exception as e:
                    raise HTTPException(status_code=422, detail="innertube: " + str(e)[:200])
        else:
            fmt = "bestaudio/best" if audio_only else (
                f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/b[height<={height}][ext=mp4]/"
                f"bv*[height<={height}]+ba/b[height<={height}]/b")
            opts = {**BASE_OPTS, "format": fmt,
                    "outtmpl": os.path.join(workdir, "media.%(ext)s"),
                    "merge_output_format": "mp4", "max_filesize": 400 * 1024 * 1024,
                    "concurrent_fragment_downloads": 4}
            if audio_only:
                opts["postprocessors"] = [{"key": "FFmpegExtractAudio",
                                           "preferredcodec": "mp3", "preferredquality": "192"}]
            with LOCK:
                try:
                    with yt_dlp.YoutubeDL(opts) as ydl:
                        d = ydl.extract_info(url, download=True)
                        title = d.get("title") or "video"
                        got_path = ydl.prepare_filename(d)
                        if not os.path.exists(got_path):
                            cands = glob.glob(os.path.join(workdir, "media.*"))
                            if cands:
                                got_path = max(cands, key=os.path.getsize)
                except Exception as e:
                    if "tiktok" in url.lower():
                        fb = tiktok_fallback(url, workdir)
                        if fb:
                            got_path, title = fb
                        else:
                            raise HTTPException(status_code=422, detail=short_err(e))
                    else:
                        raise HTTPException(status_code=422, detail=short_err(e))

        if not got_path or not os.path.exists(got_path):
            raise HTTPException(status_code=500, detail="الملف مش اتكون")

        ext = os.path.splitext(got_path)[1].lstrip(".") or ("mp3" if audio_only else "mp4")
        size = os.path.getsize(got_path)

        from starlette.background import BackgroundTask
        return FileResponse(
            got_path,
            media_type="audio/mpeg" if ext == "mp3" else "video/mp4",
            filename=safe_name(title, ext),
            headers={"Content-Length": str(size), "Access-Control-Allow-Origin": "*"},
            background=BackgroundTask(lambda p=workdir: shutil.rmtree(p, ignore_errors=True)),
        )
    except HTTPException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=short_err(e))
