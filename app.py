"""MoOsbah DL — video downloader API (FastAPI + yt-dlp).

Security posture:
- every user-supplied URL goes through ssrf_guard.validate_url() (scheme, no credentials,
  allow-listed platforms, DNS resolved and checked to be public)
- media URLs fetched by this process go through ssrf_guard.assert_public_host()
- per-IP rate limits (ratelimit.py), bounded concurrency, size/time caps
- details of upstream failures go to the server log only; users get fixed messages
"""

import glob
import logging
import os
import re
import shutil
import tempfile
import threading

import requests
import yt_dlp
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

from ratelimit import enforce_rate_limit
from ssrf_guard import (
    MAX_CONCURRENT_DOWNLOADS,
    BadURL,
    assert_public_host,
    validate_url,
    ydl_options,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("moosbah-dl")

app = FastAPI(title="MoOsbah DL", docs_url=None, redoc_url=None, openapi_url=None)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://moosbah-dl.pages.dev"],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type"],
    expose_headers=["Content-Disposition"],
    max_age=600,
)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

BASE_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "geo_bypass": True,
    "http_headers": {"User-Agent": UA},
}

ALLOWED_Q = {"1080", "720", "480", "audio"}

MSG_BUSY = "الأداة مشغولة دلوقتي، جرب بعد شوية"
MSG_SOURCE = "مش قادر أجيب الفيديو ده، جرب لينك تاني"
MSG_BAD_Q = "الجودة غير مدعومة"
MSG_FILE = "مش قادر أجهّز الملف ده، جرب تاني"
MSG_PLATFORM = "المنصة نفسها رافضة تحميل الفيديو ده من السيرفر — جرّب لينك تاني"

# Upstream refusals (datacenter IP blocks, login walls, throttling). Matched against the
# exception text only to pick a clearer user message; the text itself never reaches the user.
_REFUSAL_HINTS = (
    "ip address is blocked",
    "empty media response",
    "sign in to confirm",
    "login required",
    "requires authentication",
    "http error 429",
    "too many requests",
    "rate-limit reached",
    "rate limit reached",
    "not available in your country",
    "private video",
    "video is private",
    "this post is unavailable",
    "requested content is not available",
)


def refusal_detail(exc) -> str:
    """Pick the user-facing message for an upstream failure (never the raw error)."""
    txt = str(exc).lower()
    if any(h in txt for h in _REFUSAL_HINTS):
        return MSG_PLATFORM
    return MSG_SOURCE


_slots = threading.BoundedSemaphore(MAX_CONCURRENT_DOWNLOADS)


def safe_name(name, ext):
    """Filename for Content-Disposition: no quotes, backslashes, semicolons or newlines."""
    name = name or "video"
    name = re.sub(r'[\\/:*?"<>|;\r\n\t]+', " ", name)
    name = name.replace('"', "_").replace("\\", "_").replace(";", "_")
    name = re.sub(r"\s+", " ", name).strip()[:120] or "video"
    return f"{name}.{ext}"


def tiktok_fallback(url, workdir):
    """TikTok via the free tikwm API when yt-dlp is blocked."""
    api = "https://www.tikwm.com/api/"
    assert_public_host(api)
    r = requests.post(api, data={"url": url, "hd": 1}, timeout=25,
                      headers={"User-Agent": UA})
    j = r.json()
    if j.get("code") != 0:
        return None
    d = j.get("data") or {}
    play = d.get("hdplay") or d.get("play")
    if not play:
        return None
    if play.startswith("/"):
        play = "https://www.tikwm.com" + play
    play = assert_public_host(play)
    path = os.path.join(workdir, "tiktok.mp4")
    with requests.get(play, stream=True, timeout=60, headers={"User-Agent": UA}) as rr:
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
def api_info(req: InfoReq, request: Request):
    enforce_rate_limit(request, "/api/info")

    try:
        url = validate_url(req.url or "")
    except BadURL as e:
        raise HTTPException(status_code=400, detail=e.message)

    try:
        with yt_dlp.YoutubeDL(ydl_options({**BASE_OPTS, "skip_download": True})) as ydl:
            d = ydl.extract_info(url, download=False)
    except Exception as e:
        logger.exception("info extraction failed")
        raise HTTPException(status_code=502, detail=refusal_detail(e))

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
def api_download(request: Request, url: str = Query(...), q: str = Query("720")):
    enforce_rate_limit(request, "/api/download")

    try:
        url = validate_url(url)
    except BadURL as e:
        raise HTTPException(status_code=400, detail=e.message)

    if q not in ALLOWED_Q:
        raise HTTPException(status_code=400, detail=MSG_BAD_Q)

    if not _slots.acquire(timeout=20):
        raise HTTPException(status_code=429, detail=MSG_BUSY)

    workdir = tempfile.mkdtemp(prefix="dl-", dir="/tmp")
    try:
        height = int(q) if q.isdigit() else 720
        audio_only = q == "audio"

        fmt = "bestaudio/best" if audio_only else (
            f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/b[height<={height}][ext=mp4]/"
            f"bv*[height<={height}]+ba/b[height<={height}]/b")
        opts = ydl_options({
            **BASE_OPTS,
            "format": fmt,
            "outtmpl": os.path.join(workdir, "media.%(ext)s"),
            "merge_output_format": "mp4",
            "concurrent_fragment_downloads": 2,
        })
        if audio_only:
            opts["postprocessors"] = [{"key": "FFmpegExtractAudio",
                                       "preferredcodec": "mp3", "preferredquality": "192"}]

        got_path, title = None, "video"
        dl_exc = None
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
            logger.exception("download failed via yt-dlp")
            dl_exc = e
            got_path = None

        if not got_path or not os.path.exists(got_path):
            if "tiktok" in url.lower():
                try:
                    fb = tiktok_fallback(url, workdir)
                except BadURL as e:
                    raise HTTPException(status_code=400, detail=e.message)
                except Exception:
                    logger.exception("tiktok fallback failed")
                    fb = None
                if fb:
                    got_path, title = fb
            if not got_path or not os.path.exists(got_path):
                raise HTTPException(status_code=502, detail=refusal_detail(dl_exc) if dl_exc else MSG_SOURCE)

        ext = os.path.splitext(got_path)[1].lstrip(".") or ("mp3" if audio_only else "mp4")
        size = os.path.getsize(got_path)

        from starlette.background import BackgroundTask
        return FileResponse(
            got_path,
            media_type="audio/mpeg" if ext == "mp3" else "video/mp4",
            filename=safe_name(title, ext),
            headers={"Content-Length": str(size)},
            background=BackgroundTask(lambda p=workdir: shutil.rmtree(p, ignore_errors=True)),
        )
    except HTTPException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    except BadURL as e:
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=e.message)
    except Exception:
        logger.exception("download failed")
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(status_code=502, detail=MSG_FILE)
    finally:
        _slots.release()
