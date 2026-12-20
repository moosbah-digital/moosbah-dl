import os, re, glob, shutil, tempfile, threading, time
from typing import Optional

import requests
import yt_dlp
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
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

# YouTube blocks most datacenter IPs for the default clients; try a few in turn.
YT_CLIENTS = [None, "android_vr", "tv_embedded", "ios", "mweb"]


def yt_opts(client):
    o = dict(BASE_OPTS)
    if client:
        o["extractor_args"] = {"youtube": {"player_client": [client]}}
    return o


def ydl_with_fallback(url, extra, download):
    """Run yt-dlp, retrying YouTube with alternate player clients."""
    last = None
    for client in YT_CLIENTS:
        try:
            with yt_dlp.YoutubeDL({**yt_opts(client), **extra}) as ydl:
                return ydl.extract_info(url, download=download), ydl
        except Exception as e:
            last = e
            msg = str(e).lower()
            if "youtube" not in url.lower() and "youtu" not in msg:
                raise
            continue
    raise last


def safe_name(name: str, ext: str) -> str:
    name = (name or "video").strip()
    name = re.sub(r"[\\/:*?\"<>|\r\n\t]+", " ", name)
    name = re.sub(r"\s+", " ", name).strip()[:90] or "video"
    return f"{name}.{ext}"


def info_for(url: str):
    d, _ = ydl_with_fallback(url, {"skip_download": True}, False)
    return d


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
    try:
        d = info_for(url)
    except Exception as e:
        raise HTTPException(status_code=422, detail=short_err(e))

    heights = set()
    for f in (d.get("formats") or []):
        h = f.get("height")
        if h and f.get("vcodec") not in (None, "none"):
            heights.add(int(h))
    return {
        "title": d.get("title") or d.get("description") or "video",
        "duration": d.get("duration"),
        "thumbnail": d.get("thumbnail"),
        "uploader": d.get("uploader") or d.get("channel") or d.get("uploader_id"),
        "extractor": d.get("extractor_key") or d.get("extractor"),
        "webpage_url": d.get("webpage_url") or url,
        "heights": sorted(heights, reverse=True)[:8],
        "has_audio_only": True,
    }


def short_err(e: Exception) -> str:
    msg = str(e)
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)
    msg = msg.replace("ERROR: ", "").strip()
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


def tiktok_fallback(url: str, workdir: str):
    """TikTok via the free tikwm API when yt-dlp is blocked."""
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
    with requests.get(play, stream=True, timeout=120, headers={"User-Agent": UA}) as rr:
        rr.raise_for_status()
        with open(path, "wb") as fh:
            for chunk in rr.iter_content(1 << 16):
                fh.write(chunk)
    title = d.get("title") or "tiktok"
    return path, title


@app.get("/api/download")
def api_download(url: str = Query(...), q: str = Query("720")):
    url = url.strip()
    if not re.match(r"^https?://", url):
        raise HTTPException(status_code=400, detail="اللينك مش صحيح")

    workdir = tempfile.mkdtemp(prefix="dl-", dir="/tmp")
    audio_only = q == "audio"
    try:
        height = 1080
        if q.isdigit():
            height = max(144, min(int(q), 2160))

        if audio_only:
            fmt = "bestaudio/best"
        else:
            fmt = (
                f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/"
                f"b[height<={height}][ext=mp4]/"
                f"bv*[height<={height}]+ba/b[height<={height}]/b"
            )

        opts = {
            **BASE_OPTS,
            "format": fmt,
            "outtmpl": os.path.join(workdir, "media.%(ext)s"),
            "merge_output_format": "mp4",
            "max_filesize": 400 * 1024 * 1024,
            "concurrent_fragment_downloads": 4,
        }
        if audio_only:
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]

        title = "video"
        got_path = None
        with LOCK:
            try:
                if True:
                    d, ydl = ydl_with_fallback(url, {k: v for k, v in opts.items() if k != "quiet"}, True)
                    title = d.get("title") or "video"
                    got_path = ydl.prepare_filename(d)
                    if not os.path.exists(got_path):
                        cands = [p for p in glob.glob(os.path.join(workdir, "media.*"))]
                        if cands:
                            got_path = max(cands, key=os.path.getsize)
            except Exception as e:
                # TikTok sometimes blocks datacenter IPs; try the free API.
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
        fname = safe_name(title, ext)
        size = os.path.getsize(got_path)

        def cleanup(path=workdir):
            shutil.rmtree(path, ignore_errors=True)

        from starlette.background import BackgroundTask
        return FileResponse(
            got_path,
            media_type="audio/mpeg" if ext == "mp3" else "video/mp4",
            filename=fname,
            headers={"Content-Length": str(size), "Access-Control-Allow-Origin": "*"},
            background=BackgroundTask(cleanup),
        )
    except HTTPException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=short_err(e))
