#!/usr/bin/env python3
"""
Video Downloader — backend.

Design notes
------------
* Standard library HTTP server (no web framework needed) + yt-dlp for
  extraction of *public* media the user has the right to download.
* No cookies / login / DRM circumvention: private or protected content
  fails with a clear message.
* SSRF protection: only https URLs whose hostname belongs to an allow-listed
  platform are accepted, and yt-dlp is invoked with a fixed option set.
* Downloads run as background jobs in a temp directory, are served once the
  job completes, and are deleted after a short TTL. Nothing is persisted.
"""
from __future__ import annotations

import base64
import hmac
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, unquote, quote

try:
    import yt_dlp
    from yt_dlp.utils import DownloadError, ExtractorError
except ImportError:  # pragma: no cover
    yt_dlp = None

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", tempfile.gettempdir())) / "video-downloader-jobs"
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

PORT = int(os.environ.get("PORT", "8080"))
HOST = os.environ.get("HOST", "0.0.0.0")
MAX_FILE_BYTES = int(os.environ.get("MAX_FILE_MB", "2048")) * 1024 * 1024
JOB_TTL_SECONDS = int(os.environ.get("JOB_TTL_MINUTES", "30")) * 60
MAX_CONCURRENT_JOBS = int(os.environ.get("MAX_CONCURRENT_JOBS", "3"))
RATE_LIMIT_PER_MINUTE = int(os.environ.get("RATE_LIMIT_PER_MINUTE", "20"))
# Optional password for personal deployments: when set, the whole site
# (except /api/health) requires HTTP Basic auth with this password.
ACCESS_PASSWORD = os.environ.get("ACCESS_PASSWORD", "")

# hostname suffix -> (platform key, display name)
PLATFORMS: dict[str, tuple[str, str]] = {
    "youtube.com": ("youtube", "YouTube"),
    "youtu.be": ("youtube", "YouTube"),
    "youtube-nocookie.com": ("youtube", "YouTube"),
    "tiktok.com": ("tiktok", "TikTok"),
    "instagram.com": ("instagram", "Instagram"),
    "facebook.com": ("facebook", "Facebook"),
    "fb.watch": ("facebook", "Facebook"),
    "x.com": ("x", "X (Twitter)"),
    "twitter.com": ("x", "X (Twitter)"),
    "snapchat.com": ("snapchat", "Snapchat Spotlight"),
    "pinterest.com": ("pinterest", "Pinterest"),
    "pin.it": ("pinterest", "Pinterest"),
    "reddit.com": ("reddit", "Reddit"),
    "redd.it": ("reddit", "Reddit"),
    "vimeo.com": ("vimeo", "Vimeo"),
    "dailymotion.com": ("dailymotion", "Dailymotion"),
    "dai.ly": ("dailymotion", "Dailymotion"),
    "twitch.tv": ("twitch", "Twitch"),
    "threads.net": ("threads", "Threads"),
    "threads.com": ("threads", "Threads"),
}

# Platforms for which the installed yt-dlp ships a working extractor for
# public links. Threads currently has no extractor, so it is detected and
# reported honestly instead of pretending to work.
EXTRACTOR_AVAILABLE = {
    "youtube", "tiktok", "instagram", "facebook", "x", "snapchat",
    "pinterest", "reddit", "vimeo", "dailymotion", "twitch",
}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message_ar: str, message_en: str):
        super().__init__(message_en)
        self.status, self.code = status, code
        self.message_ar, self.message_en = message_ar, message_en


def detect_platform(url: str) -> tuple[str, str]:
    """Validate a user URL and return (platform_key, display_name)."""
    if not isinstance(url, str) or not url.strip():
        raise ApiError(400, "empty_url", "الصق رابط الفيديو أولاً.", "Paste a video URL first.")
    url = url.strip()
    if len(url) > 2048:
        raise ApiError(400, "url_too_long", "الرابط طويل جداً.", "The URL is too long.")
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise ApiError(400, "https_required", "يجب أن يبدأ الرابط بـ https://", "The URL must start with https://")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or re.fullmatch(r"[0-9.]+", host) or ":" in host:
        raise ApiError(400, "bad_host", "رابط غير صالح.", "Invalid URL host.")
    if parsed.username or parsed.password:
        raise ApiError(400, "bad_url", "رابط غير صالح.", "Invalid URL.")
    for suffix, info in PLATFORMS.items():
        if host == suffix or host.endswith("." + suffix):
            return info
    raise ApiError(
        400, "unsupported_platform",
        "هذه المنصة غير مدعومة حالياً. الصق رابطاً من إحدى المنصات المدعومة.",
        "This platform is not supported yet. Paste a link from a supported platform.",
    )


def require_rights(payload: dict) -> None:
    if payload.get("rightsConfirmed") is not True:
        raise ApiError(
            400, "rights_not_confirmed",
            "أكّد أولاً أنك تملك حق تنزيل هذا المحتوى أو أن المنصة تسمح بتنزيله.",
            "Please confirm you have the right to download this content.",
        )


def base_ydl_opts() -> dict:
    # yt-dlp needs a JS runtime for full YouTube format availability.
    js_runtimes = {name: {} for name in ("deno", "node") if shutil.which(name)}
    return {
        "js_runtimes": js_runtimes,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        # Parallel fragments + chunked reads avoid the severe single-stream
        # throttling some platforms apply to DASH downloads.
        "concurrent_fragment_downloads": 4,
        "http_chunk_size": 10 * 1024 * 1024,
        "max_filesize": MAX_FILE_BYTES,
        # Never use the operator's browser cookies or any login session.
        "cookiefile": None,
        "cookiesfrombrowser": None,
    }


def extract_info(url: str) -> dict:
    if yt_dlp is None:
        raise ApiError(503, "extractor_missing",
                       "أداة الاستخراج غير مثبّتة على الخادم. ثبّت المتطلبات أولاً.",
                       "yt-dlp is not installed on the server.")
    try:
        with yt_dlp.YoutubeDL(base_ydl_opts()) as ydl:
            info = ydl.extract_info(url, download=False)
    except (DownloadError, ExtractorError) as exc:
        raise friendly_extract_error(str(exc)) from exc
    if not info:
        raise ApiError(422, "no_info", "تعذّر قراءة معلومات هذا الرابط.",
                       "Could not read information from this link.")
    if info.get("_type") == "playlist" and info.get("entries"):
        entries = [e for e in info["entries"] if e]
        if not entries:
            raise ApiError(422, "empty_playlist", "لا توجد مقاطع في هذا الرابط.",
                           "No videos found at this link.")
        info = entries[0]
    return info


def friendly_extract_error(raw: str) -> ApiError:
    low = raw.lower()
    if any(k in low for k in ("private", "login", "sign in", "cookies", "age", "members-only", "not available in your country", "geo")):
        return ApiError(422, "restricted",
                        "هذا المحتوى خاص أو يتطلب تسجيل دخول أو مقيّد جغرافياً، ولا يمكن تنزيله من هنا.",
                        "This content is private, requires login, or is region-restricted.")
    if any(k in low for k in ("drm", "protected")):
        return ApiError(422, "drm",
                        "هذا المحتوى محمي بتقنية DRM ولا يمكن تنزيله.",
                        "This content is DRM-protected and cannot be downloaded.")
    if any(k in low for k in ("unsupported url", "no suitable extractor", "unable to extract")):
        return ApiError(422, "unsupported_link",
                        "هذا النوع من الروابط غير مدعوم من المنصة حالياً (قد يكون رابط صفحة لا رابط فيديو مباشر).",
                        "This link type is not supported (it may be a page link, not a direct video).")
    if any(k in low for k in ("404", "not found", "removed", "deleted", "unavailable")):
        return ApiError(422, "unavailable",
                        "الفيديو غير متاح أو حُذف أو الرابط غير صحيح.",
                        "The video is unavailable, removed, or the link is wrong.")
    if "403" in low or "forbidden" in low:
        return ApiError(502, "platform_forbidden",
                        "رفضت المنصة تسليم الملف مؤقتاً (403). انتظر قليلاً ثم حاول مرة أخرى، أو جرّب جودة أخرى.",
                        "The platform temporarily refused to deliver the file (403). Wait a moment and retry, or try another quality.")
    if "429" in low or "too many requests" in low or "rate" in low:
        return ApiError(429, "platform_rate_limit",
                        "المنصة حدّت الطلبات مؤقتاً. انتظر قليلاً ثم حاول مرة أخرى.",
                        "The platform is rate-limiting requests. Wait a moment and retry.")
    return ApiError(422, "extract_failed",
                    "تعذّر تحليل الرابط. تأكد أنه رابط فيديو عام وصحيح ثم حاول مرة أخرى.",
                    "Could not analyze the link. Make sure it is a valid public video link.")


def quality_label(height: int | None) -> str:
    if not height:
        return "أفضل جودة متاحة"
    if height >= 2160:
        return f"{height}p 4K"
    if height >= 1440:
        return f"{height}p 2K"
    if height >= 1080:
        return f"{height}p Full HD"
    if height >= 720:
        return f"{height}p HD"
    return f"{height}p"


def _ios_compatible(ext: str, vcodec: str | None) -> bool:
    """Photos on iPhone reliably accepts MP4/MOV with H.264 (avc) video."""
    vc = (vcodec or "").lower()
    return ext in ("mp4", "mov") and (vc.startswith("avc") or vc.startswith("h264"))


def public_formats(info: dict) -> list[dict]:
    """Real formats only: one entry per (height, ext), preferring mp4 and
    formats that already contain audio; audio-only becomes MP3/M4A options.
    A leading 'best available' entry points at the highest real format."""
    best: dict[tuple, dict] = {}
    has_audio = False
    for fmt in info.get("formats") or []:
        if fmt.get("acodec") not in (None, "none"):
            has_audio = True
        if fmt.get("vcodec") in (None, "none"):
            continue
        height = fmt.get("height")
        ext = (fmt.get("ext") or "mp4").lower()
        if ext not in ("mp4", "webm", "mov", "mkv"):
            continue
        key = (height, ext)
        candidate = {
            "formatId": str(fmt.get("format_id")),
            "kind": "video",
            "height": height,
            "width": fmt.get("width"),
            "ext": ext,
            "label": quality_label(height),
            "fps": fmt.get("fps"),
            "filesize": fmt.get("filesize") or fmt.get("filesize_approx"),
            "hasAudio": fmt.get("acodec") not in (None, "none"),
            "vcodec": (fmt.get("vcodec") or "").split(".")[0],
            "iosCompatible": _ios_compatible(ext, fmt.get("vcodec")),
            "tbr": fmt.get("tbr") or 0,
        }
        current = best.get(key)
        # Prefer a format that already has audio, then H.264 (iOS Photos),
        # then the higher bitrate.
        rank = (candidate["hasAudio"], candidate["iosCompatible"], candidate["tbr"])
        if current is None or rank > (current["hasAudio"], current["iosCompatible"], current["tbr"]):
            best[key] = candidate
    formats = sorted(best.values(), key=lambda f: (-(f["height"] or 0), f["ext"] != "mp4"))
    for fmt in formats:
        fmt.pop("tbr", None)
    if formats:
        top = dict(formats[0])
        top.update({"formatId": "best-video", "label": "أعلى جودة متاحة",
                    "labelEn": "Best available quality", "isBest": True})
        formats.insert(0, top)
    if has_audio:
        formats.append({
            "formatId": "audio-mp3", "kind": "audio", "height": None, "width": None,
            "ext": "mp3", "label": "صوت فقط MP3", "labelEn": "Audio only MP3",
            "fps": None, "filesize": None, "hasAudio": True, "iosCompatible": False,
        })
        formats.append({
            "formatId": "audio-m4a", "kind": "audio", "height": None, "width": None,
            "ext": "m4a", "label": "صوت فقط M4A (الأصلي)", "labelEn": "Audio only M4A (original)",
            "fps": None, "filesize": None, "hasAudio": True, "iosCompatible": False,
        })
    return formats


GIF_WIDTHS = (240, 360, 480, 720)
GIF_FPS = (5, 10, 15, 24)
GIF_MAX_SECONDS = 30.0


def validate_gif_params(payload: dict, duration: float | None) -> dict:
    """Validate GIF trim/size options; raises ApiError with a clear reason."""
    def _num(key, default):
        try:
            return float(payload.get(key, default))
        except (TypeError, ValueError):
            raise ApiError(400, "bad_gif", "قيم GIF غير صالحة.", "Invalid GIF values.")
    start = _num("start", 0)
    end = _num("end", start + 5)
    width = int(_num("width", 480))
    fps = int(_num("fps", 15))
    quality = str(payload.get("quality") or "medium")
    if start < 0:
        raise ApiError(400, "bad_gif", "بداية المقطع لا يمكن أن تكون سالبة.",
                       "Start time cannot be negative.")
    if end <= start:
        raise ApiError(400, "bad_gif", "نهاية المقطع يجب أن تكون بعد بدايته.",
                       "End time must be after the start.")
    if end - start > GIF_MAX_SECONDS:
        raise ApiError(400, "gif_too_long",
                       f"أقصى مدة لـ GIF هي {int(GIF_MAX_SECONDS)} ثانية حتى لا يكبر حجم الملف.",
                       f"GIF length is capped at {int(GIF_MAX_SECONDS)} seconds to keep the file size sane.")
    if duration and start >= duration:
        raise ApiError(400, "bad_gif", "بداية المقطع بعد نهاية الفيديو.",
                       "Start time is past the end of the video.")
    if width not in GIF_WIDTHS or fps not in GIF_FPS or quality not in ("low", "medium", "high"):
        raise ApiError(400, "bad_gif", "خيارات GIF غير مدعومة.", "Unsupported GIF options.")
    if duration:
        end = min(end, duration)
    return {"start": start, "end": end, "width": width, "fps": fps, "quality": quality}


# ---------------------------------------------------------------- jobs
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
SEMAPHORE = threading.BoundedSemaphore(MAX_CONCURRENT_JOBS)


def cleanup_old_jobs() -> None:
    now = time.time()
    with JOBS_LOCK:
        expired = [jid for jid, j in JOBS.items() if now - j["createdAt"] > JOB_TTL_SECONDS]
        for jid in expired:
            job = JOBS.pop(jid)
            shutil.rmtree(job["dir"], ignore_errors=True)


def run_download(job_id: str, url: str, format_id: str, kind: str, ext: str = "mp4") -> None:
    job = JOBS[job_id]

    def hook(d: dict) -> None:
        if d.get("status") == "downloading":
            job["status"] = "downloading"
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            done = d.get("downloaded_bytes") or 0
            job["progress"] = round(done * 100 / total, 1) if total else None
            job["downloadedBytes"] = done
            job["totalBytes"] = total
            job["speed"] = d.get("speed")
            job["eta"] = d.get("eta")
        elif d.get("status") == "finished":
            job["progress"] = 100.0
            job["status"] = "processing"

    with SEMAPHORE:
        job["status"] = "downloading"
        opts = base_ydl_opts()
        opts.update({
            "outtmpl": str(Path(job["dir"]) / "%(title).120B [%(id)s].%(ext)s"),
            "progress_hooks": [hook],
            "windowsfilenames": True,
            "trim_file_name": 160,
        })
        if kind == "audio":
            codec = "m4a" if format_id == "audio-m4a" else "mp3"
            opts["format"] = "bestaudio/best"
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio", "preferredcodec": codec,
                "preferredquality": "192" if codec == "mp3" else "0",
            }]
        elif format_id == "best-video":
            # Highest real quality; prefer MP4 so iOS Photos can accept it.
            opts["format"] = "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b[ext=mp4]/b"
            opts["merge_output_format"] = "mp4"
        else:
            # Merge the chosen video stream with the best audio when the
            # chosen format is video-only (typical above 720p on YouTube).
            opts["format"] = f"{format_id}+bestaudio[ext=m4a]/{format_id}+bestaudio/{format_id}/best"
            # Keep the container that matches the chosen stream's codecs
            # (webm/vp9+opus or mp4/avc+aac) so the file plays everywhere.
            opts["merge_output_format"] = ext if ext in ("mp4", "webm", "mkv") else "mp4"
        info = None
        last_exc: Exception | None = None
        # Platforms (notably YouTube) intermittently answer 403 for a fresh
        # media URL; a fresh extraction usually succeeds, so retry a few times.
        for attempt in range(3):
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                last_exc = None
                break
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                for partial in Path(job["dir"]).iterdir():
                    if partial.is_file():
                        partial.unlink(missing_ok=True)
                if attempt < 2:
                    job["status"] = "downloading"
                    job["progress"] = None
                    time.sleep(2 + attempt * 3)
        try:
            if last_exc is not None:
                raise last_exc
            files = [p for p in Path(job["dir"]).iterdir() if p.is_file()]
            if not files:
                raise RuntimeError("no output file")
            output = max(files, key=lambda p: p.stat().st_size)
            job.update({
                "status": "done", "progress": 100.0,
                "file": str(output), "filename": output.name,
                "filesize": output.stat().st_size,
                "title": (info or {}).get("title"),
            })
        except Exception as exc:  # noqa: BLE001 - reported to the user
            err = friendly_extract_error(str(exc)) if isinstance(exc, (DownloadError, ExtractorError)) else None
            job.update({
                "status": "error",
                "error": {
                    "code": err.code if err else "download_failed",
                    "messageAr": err.message_ar if err else "فشل التحميل. حاول مرة أخرى أو اختر جودة أخرى.",
                    "messageEn": err.message_en if err else "Download failed. Try again or pick another quality.",
                },
            })


def run_gif(job_id: str, url: str, params: dict) -> None:
    """Download a <=720p copy, then cut + convert the chosen segment to GIF
    with a two-pass ffmpeg palette (far better quality per byte)."""
    job = JOBS[job_id]
    job_dir = Path(job["dir"])
    with SEMAPHORE:
        try:
            job["status"] = "downloading"
            job["progress"] = 10.0
            opts = base_ydl_opts()
            # Download only the chosen segment (not the whole video), so a
            # GIF from a long video stays fast and light on bandwidth.
            from yt_dlp.utils import download_range_func
            opts.update({
                "outtmpl": str(job_dir / "source.%(ext)s"),
                "format": "bv*[height<=720][ext=mp4]+ba[ext=m4a]/bv*[height<=720]+ba/b[height<=720]/b",
                "merge_output_format": "mp4",
                "windowsfilenames": True,
                "download_ranges": download_range_func(
                    None, [(params["start"], params["end"])]),
                "force_keyframes_at_cuts": True,
            })
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
            sources = [p for p in job_dir.iterdir() if p.is_file()]
            if not sources:
                raise RuntimeError("no source file")
            source = max(sources, key=lambda p: p.stat().st_size)
            job["status"] = "processing"
            job["progress"] = 60.0
            start, end = params["start"], params["end"]
            colors = {"low": 64, "medium": 128, "high": 256}[params["quality"]]
            dither = {"low": "bayer:bayer_scale=5", "medium": "bayer:bayer_scale=3",
                      "high": "sierra2_4a"}[params["quality"]]
            vf = (f"fps={params['fps']},scale={params['width']}:-1:flags=lanczos,"
                  f"split[a][b];[a]palettegen=max_colors={colors}:stats_mode=diff[p];"
                  f"[b][p]paletteuse=dither={dither}")
            output = job_dir / "clip.gif"
            # Source is already cut to [start, end] by download_ranges.
            cmd = ["ffmpeg", "-y", "-t", str(end - start),
                   "-i", str(source), "-vf", vf, "-loop", "0", str(output)]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            if proc.returncode != 0 or not output.is_file() or output.stat().st_size == 0:
                raise RuntimeError("ffmpeg gif failed: " + (proc.stderr or "")[-400:])
            source.unlink(missing_ok=True)
            job.update({
                "status": "done", "progress": 100.0,
                "file": str(output), "filename": output.name,
                "filesize": output.stat().st_size,
                "title": (info or {}).get("title"),
            })
        except Exception as exc:  # noqa: BLE001 - reported to the user
            err = friendly_extract_error(str(exc)) if isinstance(exc, (DownloadError, ExtractorError)) else None
            job.update({
                "status": "error",
                "error": {
                    "code": err.code if err else "gif_failed",
                    "messageAr": err.message_ar if err else "فشل إنشاء GIF. جرّب مدة أقصر أو حجماً أصغر.",
                    "messageEn": err.message_en if err else "GIF creation failed. Try a shorter clip or smaller size.",
                },
            })


# ---------------------------------------------------------------- http
RATE: dict[str, list[float]] = {}
RATE_LOCK = threading.Lock()


def rate_limited(ip: str) -> bool:
    now = time.time()
    with RATE_LOCK:
        hits = [t for t in RATE.get(ip, []) if now - t < 60]
        hits.append(now)
        RATE[ip] = hits
        return len(hits) > RATE_LIMIT_PER_MINUTE


class Handler(BaseHTTPRequestHandler):
    server_version = "VideoDownloader/2.0"

    def log_message(self, fmt, *args):  # keep logs free of user URLs
        pass

    # -- helpers
    def send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, err: ApiError) -> None:
        self.send_json(err.status, {"ok": False, "error": {
            "code": err.code, "messageAr": err.message_ar, "messageEn": err.message_en}})

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 16384:
            raise ApiError(400, "bad_body", "طلب غير صالح.", "Invalid request body.")
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "bad_json", "طلب غير صالح.", "Invalid JSON.")
        if not isinstance(data, dict):
            raise ApiError(400, "bad_json", "طلب غير صالح.", "Invalid JSON.")
        return data

    def authorized(self, path: str) -> bool:
        if not ACCESS_PASSWORD or path == "/api/health":
            return True
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            decoded = base64.b64decode(header[6:]).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return False
        _, _, password = decoded.partition(":")
        return hmac.compare_digest(password, ACCESS_PASSWORD)

    def require_auth(self, path: str) -> bool:
        if self.authorized(path):
            return True
        body = "Password required".encode()
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Video Downloader", charset="UTF-8"')
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return False

    # -- routes
    def do_GET(self):  # noqa: N802
        cleanup_old_jobs()
        path = urlparse(self.path).path
        if not self.require_auth(path):
            return None
        try:
            if path == "/api/health":
                return self.send_json(200, {
                    "ok": True,
                    "extractor": getattr(yt_dlp.version, "__version__", None) if yt_dlp else None,
                    "ffmpeg": shutil.which("ffmpeg") is not None,
                })
            if path.startswith("/api/jobs/") and path.endswith("/file"):
                return self.serve_file(path.split("/")[3])
            if path.startswith("/api/jobs/"):
                return self.job_status(path.split("/")[3])
            return self.serve_static(path)
        except ApiError as err:
            return self.send_error_json(err)
        except BrokenPipeError:
            return None

    def do_POST(self):  # noqa: N802
        cleanup_old_jobs()
        path = urlparse(self.path).path
        if not self.require_auth(path):
            return None
        try:
            if rate_limited(self.client_address[0]):
                raise ApiError(429, "rate_limited",
                               "طلبات كثيرة في وقت قصير. انتظر دقيقة ثم حاول.",
                               "Too many requests. Wait a minute and retry.")
            payload = self.read_json()
            if path == "/api/analyze":
                return self.analyze(payload)
            if path == "/api/download":
                return self.start_download(payload)
            if path == "/api/gif":
                return self.start_gif(payload)
            raise ApiError(404, "not_found", "غير موجود.", "Not found.")
        except ApiError as err:
            return self.send_error_json(err)

    # -- actions
    def analyze(self, payload: dict) -> None:
        url = (payload.get("url") or "").strip()
        platform, platform_name = detect_platform(url)
        require_rights(payload)
        if platform not in EXTRACTOR_AVAILABLE:
            raise ApiError(
                422, "platform_no_extractor",
                f"روابط {platform_name} لا تملك حالياً آلية استخراج عامة موثوقة، لذلك لا ندّعي دعمها. "
                "استخدم خيار التنزيل داخل التطبيق إن أتاحه صاحب المحتوى.",
                f"{platform_name} has no reliable public extraction method right now, "
                "so we do not claim to support it.")
        info = extract_info(url)
        formats = public_formats(info)
        if not formats:
            raise ApiError(422, "no_formats",
                           "لم نجد صيغ فيديو قابلة للتنزيل في هذا الرابط.",
                           "No downloadable video formats were found.")
        preview = None
        for fmt in info.get("formats") or []:
            if (fmt.get("ext") == "mp4" and fmt.get("vcodec") not in (None, "none")
                    and fmt.get("acodec") not in (None, "none") and fmt.get("url")):
                preview = fmt["url"]  # progressive mp4, best effort preview
        self.send_json(200, {"ok": True, "video": {
            "platform": platform, "platformName": platform_name,
            "title": info.get("title"), "uploader": info.get("uploader"),
            "duration": info.get("duration"), "thumbnail": info.get("thumbnail"),
            "viewCount": info.get("view_count"), "uploadDate": info.get("upload_date"),
            "webpageUrl": info.get("webpage_url") or url,
            "previewUrl": preview, "formats": formats,
        }})

    def start_download(self, payload: dict) -> None:
        url = (payload.get("url") or "").strip()
        platform, _ = detect_platform(url)
        require_rights(payload)
        if platform not in EXTRACTOR_AVAILABLE:
            raise ApiError(422, "platform_no_extractor",
                           "هذه المنصة غير مدعومة فعلياً حالياً.",
                           "This platform is not actually supported right now.")
        format_id = str(payload.get("formatId") or "")
        kind = payload.get("kind")
        if kind not in ("video", "audio") or not re.fullmatch(r"[A-Za-z0-9._\-+]{1,64}", format_id):
            raise ApiError(400, "bad_format", "اختر جودة صالحة.", "Choose a valid quality.")
        # Re-verify the requested format really exists for this video, so the
        # client cannot inject arbitrary yt-dlp format selectors.
        ext = "mp4"
        if kind == "audio" and format_id not in ("audio-mp3", "audio-m4a"):
            raise ApiError(400, "bad_format", "اختر صيغة صوت صالحة.", "Choose a valid audio format.")
        if kind == "video" and format_id != "best-video":
            info = extract_info(url)
            match = next((f for f in info.get("formats") or []
                          if str(f.get("format_id")) == format_id), None)
            if match is None:
                raise ApiError(400, "format_not_available",
                               "هذه الجودة غير متاحة لهذا الفيديو. حلّل الرابط من جديد.",
                               "That quality is not available for this video. Analyze again.")
            ext = (match.get("ext") or "mp4").lower()
        job_id = uuid.uuid4().hex
        job_dir = DOWNLOAD_DIR / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        job = {"id": job_id, "status": "queued", "progress": None,
               "createdAt": time.time(), "dir": str(job_dir), "file": None}
        with JOBS_LOCK:
            JOBS[job_id] = job
        threading.Thread(target=run_download, args=(job_id, url, format_id, kind, ext),
                         daemon=True).start()
        self.send_json(202, {"ok": True, "jobId": job_id})

    def start_gif(self, payload: dict) -> None:
        url = (payload.get("url") or "").strip()
        platform, _ = detect_platform(url)
        require_rights(payload)
        if platform not in EXTRACTOR_AVAILABLE:
            raise ApiError(422, "platform_no_extractor",
                           "هذه المنصة غير مدعومة فعلياً حالياً.",
                           "This platform is not actually supported right now.")
        if shutil.which("ffmpeg") is None:
            raise ApiError(503, "ffmpeg_missing", "أداة المعالجة غير متاحة على الخادم.",
                           "ffmpeg is not available on the server.")
        info = extract_info(url)
        params = validate_gif_params(payload, info.get("duration"))
        job_id = uuid.uuid4().hex
        job_dir = DOWNLOAD_DIR / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        job = {"id": job_id, "status": "queued", "progress": None,
               "createdAt": time.time(), "dir": str(job_dir), "file": None}
        with JOBS_LOCK:
            JOBS[job_id] = job
        threading.Thread(target=run_gif, args=(job_id, url, params), daemon=True).start()
        self.send_json(202, {"ok": True, "jobId": job_id})

    def job_status(self, job_id: str) -> None:
        job = JOBS.get(job_id)
        if not job:
            raise ApiError(404, "job_not_found", "انتهت صلاحية عملية التحميل. ابدأ من جديد.",
                           "This download expired. Start again.")
        self.send_json(200, {"ok": True, "job": {
            k: job.get(k) for k in
            ("id", "status", "progress", "downloadedBytes", "totalBytes",
             "speed", "eta", "filename", "filesize", "title", "error")
        }})

    def serve_file(self, job_id: str) -> None:
        job = JOBS.get(job_id)
        if not job or job.get("status") != "done" or not job.get("file"):
            raise ApiError(404, "file_not_ready", "الملف غير جاهز بعد.", "The file is not ready yet.")
        path = Path(job["file"])
        if not path.is_file() or DOWNLOAD_DIR not in path.resolve().parents:
            raise ApiError(404, "file_gone", "حُذف الملف. ابدأ التحميل من جديد.",
                           "The file was deleted. Start the download again.")
        size = path.stat().st_size
        filename = unquote(path.name)
        types = {".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
                 ".mkv": "video/x-matroska", ".mp3": "audio/mpeg", ".m4a": "audio/mp4",
                 ".gif": "image/gif"}
        inline = "inline=1" in urlparse(self.path).query
        # Range support lets Safari stream/preview large files and resume.
        start, end, status = 0, size - 1, 200
        range_header = self.headers.get("Range", "")
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:  # suffix range
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return None
            status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", types.get(path.suffix.lower(), "application/octet-stream"))
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        disposition = "inline" if inline else "attachment"
        self.send_header("Content-Disposition",
                         f"{disposition}; filename*=UTF-8''{quote(filename)}")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        with path.open("rb") as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(1024 * 256, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def serve_static(self, path: str) -> None:
        if path == "/":
            path = "/index.html"
        if path in ("/apple-touch-icon.png", "/icon-512.png"):
            size = 180 if "apple" in path else 512
            body = make_icon_png(size)
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(body)
            return None
        target = (STATIC_DIR / path.lstrip("/")).resolve()
        if STATIC_DIR.resolve() not in target.parents and target != STATIC_DIR.resolve():
            raise ApiError(404, "not_found", "غير موجود.", "Not found.")
        if not target.is_file():
            raise ApiError(404, "not_found", "غير موجود.", "Not found.")
        types = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
                 ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml",
                 ".png": "image/png", ".ico": "image/x-icon",
                 ".webmanifest": "application/manifest+json"}
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", types.get(target.suffix, "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)


_ICON_CACHE: dict[int, bytes] = {}


def make_icon_png(size: int) -> bytes:
    """Generate the app icon (gradient + download arrow) as PNG bytes with
    only the standard library, so no binary assets need to be shipped."""
    if size in _ICON_CACHE:
        return _ICON_CACHE[size]
    import struct
    import zlib

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    c1, c2 = (124, 92, 255), (0, 194, 168)
    s = size / 512.0
    half = 22 * s  # arrow stroke half-width

    def near_segment(x, y, x1, y1, x2, y2):
        dx, dy = x2 - x1, y2 - y1
        t = max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / (dx * dx + dy * dy)))
        px, py = x1 + t * dx, y1 + t * dy
        return (x - px) ** 2 + (y - py) ** 2 <= half * half

    segments = [((256, 96), (256, 304)), ((152, 216), (256, 320)),
                ((360, 216), (256, 320)), ((112, 416), (400, 416))]
    raw = bytearray()
    for yy in range(size):
        raw.append(0)  # filter: none
        for xx in range(size):
            t = (xx + yy) / (2 * size)
            r, g, b = (int(c1[i] + (c2[i] - c1[i]) * t) for i in range(3))
            x, y = xx / s, yy / s
            if any(near_segment(x, y, a[0], a[1], bb[0], bb[1]) for a, bb in segments):
                r, g, b = 255, 255, 255
            raw += bytes((r, g, b))
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
           + chunk(b"IEND", b""))
    _ICON_CACHE[size] = png
    return png


def main() -> None:
    if yt_dlp is None:
        raise SystemExit("yt-dlp is required: pip install -r requirements.txt")
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Video Downloader running on http://{HOST}:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
