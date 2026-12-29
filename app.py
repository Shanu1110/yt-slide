import io, hashlib, logging, math, os, shutil, subprocess, tempfile, threading, time
from pathlib import Path
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse
import cv2
import numpy as np
import pytesseract
import requests


def _video_download_format(include_audio):
    if include_audio:
        return (
            "bestvideo[height=720][vcodec^=avc1][ext=mp4]+bestaudio[ext=m4a]/"
            "bestvideo[height=720][ext=mp4]+bestaudio[ext=m4a]/"
            "bestvideo[height=720]+bestaudio/"
            "best[ext=mp4][height=720]/"
            "best[height=720]/"
            "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/"
            "bestvideo[height<=720]+bestaudio/"
            "best[ext=mp4][height<=720]/"
            "best[height<=720]/"
            "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/"
            "best[height<=1080]/"
            "best"
        )
    return (
        "bestvideo[height=720][ext~='^(mp4|webm)$']/"
        "best[ext=mp4][height=720]/"
        "bestvideo[height=720]/"
        "best[height=720]/"
        "bestvideo[height<=1080][height>=480][ext~='^(mp4|webm)$']/"
        "best[height<=1080][height>=480]/"
        "bestvideo[height<=720]/"
        "best[height<=720]/"
        "best"
    )


def _ytdlp_js_runtimes():
    runtimes = {}
    node_path = shutil.which("node")
    if not node_path:
        try:
            import nodejs_wheel
            candidate = Path(nodejs_wheel.__file__).parent / "bin" / ("node.exe" if os.name == "nt" else "node")
            if candidate.is_file():
                node_path = str(candidate)
        except Exception:
            node_path = None
    if node_path:
        runtimes["node"] = {"path": node_path}
    else:
        runtimes["node"] = {}
    if shutil.which("deno"):
        runtimes["deno"] = {}
    return runtimes


def _ffprobe_format_args(video_path):
    lower = str(video_path).lower()
    if lower.endswith((".webm", ".mkv")):
        return ["-f", "matroska"]
    if lower.endswith((".mp4", ".m4v", ".mov")):
        return ["-f", "mov"]
    return []


def _ocr_image_gemini(image_path, api_key, model="gemini-2.0-flash"):
    """Optional Vision OCR for math equations and handwritten slides via Gemini REST API."""
    from base64 import b64encode

    raw = Path(image_path).read_bytes()
    payload = {
        "contents": [{
            "parts": [
                {
                    "text": (
                        "Transcribe all readable text, math equations, bullet points, and labels "
                        "from this lecture slide accurately in plain text. Preserve line breaks. "
                        "Use standard Unicode math symbols (e.g. Δ, ∠, √, ≤, ≥, π, θ). "
                        "Return only the transcribed slide content with no commentary."
                    )
                },
                {
                    "inline_data": {
                        "mime_type": "image/jpeg",
                        "data": b64encode(raw).decode("ascii"),
                    }
                },
            ]
        }]
    }
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    resp = requests.post(
        endpoint,
        headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
        json=payload,
        timeout=(10, 45),
    )
    resp.raise_for_status()
    data = resp.json()
    candidates = data.get("candidates") or []
    if not candidates:
        return ""
    parts = ((candidates[0].get("content") or {}).get("parts")) or []
    return "\n".join(p.get("text", "") for p in parts if p.get("text")).strip()
import streamlit as st
import yt_dlp as youtube_dl
from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor
from PIL import Image
from pptx import Presentation
from pptx.util import Inches
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas


logger = logging.getLogger(__name__)

import re
from urllib.parse import parse_qs
from slidenotes.limits import JOB_SEMAPHORE
from slidenotes.remote_jobs import remote_job, show_downloads
from slidenotes.instagram_post import render_instagram

def _config_value(name, default=""):
    """Read configuration from environment variables first, then Streamlit Secrets."""
    value = os.environ.get(name)
    if value is not None and str(value).strip():
        return str(value).strip()
    try:
        secret = st.secrets.get(name)
        if secret is not None and str(secret).strip():
            return str(secret).strip()
    except Exception:
        pass
    return default


HOSTED = os.getenv("HOSTED", "1") == "1"
MAX_DOWNLOAD_BYTES = (2 if HOSTED else 20) * 1024**3
SLIDES_PER_PART = 100
MAX_HOURS = 6 if HOSTED else 12
RESERVE = 512 * 1024**2
cv2.setNumThreads(2)
FRAME_WORKERS = min(4, max(1, (os.cpu_count() or 2) // 2))


def ordered_frames(fn, indexes, cancel_event=None):
    """Overlap image reads and OpenCV work with a bounded, ordered queue."""
    pending = deque()
    with ThreadPoolExecutor(max_workers=FRAME_WORKERS) as pool:
        for index in indexes:
            _check_cancelled(cancel_event)
            pending.append(pool.submit(fn, index))
            if len(pending) >= 2 * FRAME_WORKERS:
                yield pending.popleft().result()
        while pending:
            _check_cancelled(cancel_event)
            yield pending.popleft().result()



def plan_scan(total, start, end, requested_interval, free_bytes):
    """Keep a bounded working set and preserve the requested detail when possible."""
    if not math.isfinite(total) or not 0 <= start < total:
        raise ValueError("The start must be before the end of the recording.")
    stop = min(end or total, total)
    duration = stop - start
    if duration <= 0:
        raise ValueError("Choose an end time after the start time.")
    budget = min(7200 if HOSTED else 86400, (free_bytes - RESERVE) // (256 * 1024))
    if budget < 1:
        raise ValueError("Temporary storage is full. Try again later.")
    maximum = min(MAX_HOURS * 3600, budget * 3)
    if duration > maximum:
        raise ValueError(
            f"This recording is {format_timestamp(total)} long. "
            f"Use the time range to process up to {maximum // 60} minutes per run "
            "with the available storage."
        )
    interval = max(requested_interval, math.ceil(2 * duration / budget) / 2)
    return duration, interval


class ProcessingCancelled(Exception):
    pass


class FrameCollection:
    """Loads sampled frames from disk on demand instead of retaining all in RAM."""

    def __init__(self, entries):
        self.entries = entries

    def __len__(self):
        return len(self.entries)

    def __getitem__(self, index):
        timestamp, path = self.entries[index]
        frame = (cv2.imdecode(np.frombuffer(path, np.uint8), cv2.IMREAD_COLOR)
                 if isinstance(path, bytes) else cv2.imread(str(path)))
        if frame is None:
            raise RuntimeError(f"Could not read sampled frame {index}")
        return timestamp, frame

    def __iter__(self):
        for index in range(len(self.entries)):
            yield self[index]


def _check_cancelled(cancel_event):
    if cancel_event and cancel_event.is_set():
        raise ProcessingCancelled()

def _update_job(job, **updates):
    with job["lock"]:
        job.update(updates)

def _validate_youtube_url(url):


    parsed = urlparse(url.strip())
    hostname = (parsed.hostname or "").lower()
    video_id = ""
    parts = parsed.path.strip("/").split("/")
    if hostname == "youtu.be":
        video_id = parts[0]
    elif hostname in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "www.youtube-nocookie.com"}:
        if parts == ["watch"]:
            video_id = parse_qs(parsed.query).get("v", [""])[0]
        elif len(parts) == 2 and parts[0] in {"shorts", "embed", "live"}:
            video_id = parts[1]
    if parsed.scheme not in {"http", "https"} or not re.fullmatch(r"[a-zA-Z0-9_-]{11}", video_id):
        raise ValueError("Enter a single YouTube video link.")
    return "https://www.youtube.com/watch?v=" + video_id


def configure_local_tools():
    paths_to_add = []
    tesseract_candidates = [
        shutil.which("tesseract"),
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
    ]
    tesseract_path = next(
        (path for path in tesseract_candidates if path and os.path.isfile(path)),
        None,
    )
    if tesseract_path:
        pytesseract.pytesseract.tesseract_cmd = tesseract_path
        paths_to_add.append(os.path.dirname(tesseract_path))

    ffmpeg_candidates = [shutil.which("ffmpeg")]
    winget_packages = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
    if winget_packages.is_dir():
        ffmpeg_candidates.extend(
            str(path)
            for package in winget_packages.glob("Gyan.FFmpeg*")
            for path in package.glob("**/bin/ffmpeg.exe")
        )
    ffmpeg_path = next(
        (path for path in ffmpeg_candidates if path and os.path.isfile(path)),
        None,
    )
    if ffmpeg_path:
        paths_to_add.append(os.path.dirname(ffmpeg_path))

    if paths_to_add:
        existing_paths = os.environ.get("PATH", "").split(os.pathsep)
        for path in paths_to_add:
            if path not in existing_paths:
                existing_paths.append(path)
        os.environ["PATH"] = os.pathsep.join(existing_paths)

    return ffmpeg_path


FFMPEG_PATH = configure_local_tools()


def load_face_cascade():
    detector = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    return None if detector.empty() else detector

FACE_CASCADE = load_face_cascade()

def download_video(url, progress_callback, cancel_event, directory, include_audio=False):
    byte_limit = min(MAX_DOWNLOAD_BYTES, shutil.disk_usage(directory).free - RESERVE)
    if byte_limit <= 0:
        raise ValueError("Temporary storage is full. Try again later.")
    def progress(data):
        _check_cancelled(cancel_event)
        size = data.get("downloaded_bytes") or 0
        if size > byte_limit:
            raise ValueError("Video exceeds the download limit.")
        total = data.get("total_bytes") or data.get("total_bytes_estimate")
        progress_callback(dict(status="downloading", downloaded=size, total=total,
                               percent=min(size / total, 1) if total else None,
                               speed=data.get("speed"), eta=data.get("eta")))

    target = Path(directory) / "source.%(ext)s"
    fmt = _video_download_format(include_audio)
    opts = {
        "format": fmt,
        "outtmpl": str(target), "noplaylist": True, "quiet": True,
        "max_filesize": byte_limit, "retries": 2,
        "progress_hooks": [progress], "cachedir": False,
        "js_runtimes": _ytdlp_js_runtimes(),
        "noprogress": True,
        "skip_unavailable_fragments": False,
        "fragment_retries": 1,
        "concurrent_fragment_downloads": 4,
        "socket_timeout": 20,
    }
    if include_audio:
        opts["merge_output_format"] = "mp4"
    with youtube_dl.YoutubeDL(opts) as downloader:
        info = downloader.extract_info(_validate_youtube_url(url), download=False, process=False)
        duration = info.get("duration")
        if info.get("is_live") or not duration or not math.isfinite(duration) or duration <= 0 or duration > 86400:
            raise ValueError("Choose a completed recording with a known duration.")
        _check_cancelled(cancel_event)
        downloader.process_ie_result(info, download=True)
        found = next(
            (Path(directory) / name for name in ("source.mp4", "source.webm", "source.mkv")
             if (Path(directory) / name).is_file()),
            None,
        )
        if found is None:
            found = next(
                (p for p in sorted(Path(directory).glob("source.*"))
                 if p.is_file() and not p.name.endswith((".part", ".ytdl"))),
                target,
            )
        target = found
    if not target.exists() or target.stat().st_size > byte_limit:
        raise ValueError("No recording within the download limit was available.")
    return str(target), duration


def slice_storyboard_sheet(image_bytes, rows, columns, start_time, duration):
    """Slice a tiled storyboard sprite sheet into ordered (timestamp, frame) tuples."""
    if rows < 1 or columns < 1 or duration <= 0:
        return []
    sheet = cv2.imdecode(np.frombuffer(image_bytes, np.uint8), cv2.IMREAD_COLOR)
    if sheet is None:
        return []
    height, width = sheet.shape[:2]
    tile_h, tile_w = height // rows, width // columns
    if tile_h < 20 or tile_w < 20:
        return []
    total_slots = rows * columns
    slot_duration = duration / total_slots
    tiles = []
    for index in range(total_slots):
        row, col = divmod(index, columns)
        tile = sheet[row * tile_h:(row + 1) * tile_h, col * tile_w:(col + 1) * tile_w]
        tiles.append((start_time + index * slot_duration, tile))
    return tiles


def _ffmpeg_header_args(http_headers):
    if not http_headers:
        return []
    allowed = ("user-agent", "accept", "accept-language", "referer", "origin")
    lines = []
    for key, value in http_headers.items():
        if key.lower() in allowed and value and "\r" not in str(value) and "\n" not in str(value):
            lines.append(f"{key}: {value}")
    if not lines:
        return []
    return ["-headers", "\r\n".join(lines) + "\r\n"]


def _best_storyboard_and_stream(info):
    """Pick the sharpest storyboard sprite sheet format and a direct 720p video URL."""
    formats = info.get("formats") or []
    storyboards = [
        fmt for fmt in formats
        if fmt.get("fragments")
        and fmt.get("rows") and fmt.get("columns")
        and (fmt.get("format_note") == "storyboard" or fmt.get("ext") == "mhtml" or fmt.get("vcodec") == "none")
    ]
    storyboard = max(
        storyboards,
        key=lambda f: (f.get("width") or 0) * (f.get("height") or 0),
        default=None,
    )
    direct = [
        fmt for fmt in formats
        if (fmt.get("height") or 0) >= 360
        and (fmt.get("height") or 0) <= 1080
        and fmt.get("ext") in ("mp4", "webm")
        and fmt.get("vcodec") not in (None, "none")
        and fmt.get("protocol") in ("https", "http")
        and (fmt.get("url") or "").startswith(("https://", "http://"))
    ]
    # Prefer exact 720p, then mp4/h264 for reliable fast HTTP range seeking.
    stream = max(
        direct,
        key=lambda f: (
            f.get("height") == 720,
            (f.get("height") or 0) >= 480,
            f.get("ext") == "mp4",
            str(f.get("vcodec", "")).startswith("avc"),
            f.get("tbr") or 0,
        ),
        default=None,
    )
    return storyboard, stream


def _fetch_storyboard_slides(url, start_seconds, end_seconds, options, cancel_event, progress_cb=None, require_stream=True):
    """Fetch storyboard sprite sheets and return unique slide (timestamp, frame) tuples."""
    clean_url = _validate_youtube_url(url)
    opts = {
        "quiet": True, "noplaylist": True, "cachedir": False,
        "js_runtimes": _ytdlp_js_runtimes(),
        "socket_timeout": 20,
    }
    with youtube_dl.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(clean_url, download=False)
    duration = info.get("duration")
    if info.get("is_live") or not duration or not math.isfinite(duration) or duration <= 0 or duration > 86400:
        raise ValueError("Choose a completed recording with a known duration.")
    stop = min(end_seconds or duration, duration)
    if not 0 <= start_seconds < stop:
        raise ValueError("Choose an end time after the start time.")
    storyboard, stream = _best_storyboard_and_stream(info)
    if not storyboard or (require_stream and not stream):
        raise RuntimeError("No storyboard or direct video stream available.")

    rows, cols = int(storyboard["rows"]), int(storyboard["columns"])
    fragments = storyboard["fragments"]
    headers = dict(info.get("http_headers") or {})
    headers.update(storyboard.get("http_headers") or {})

    windowed = []
    cursor = 0.0
    for frag in fragments:
        frag_dur = float(frag.get("duration") or 0)
        frag_url = frag.get("url")
        if frag_dur <= 0 or not frag_url:
            continue
        if cursor + frag_dur >= start_seconds and cursor <= stop:
            windowed.append((cursor, frag_dur, frag_url))
        cursor += frag_dur
    if not windowed:
        raise RuntimeError("No storyboard fragments cover the requested range.")

    tiles = []
    total_bytes = 0
    max_sheet_bytes = 25 * 1024**2
    for idx, (frag_start, frag_dur, frag_url) in enumerate(windowed):
        _check_cancelled(cancel_event)
        with requests.get(frag_url, headers=headers, timeout=(6, 15), stream=True) as resp:
            resp.raise_for_status()
            buf = bytearray()
            for chunk in resp.iter_content(65536):
                _check_cancelled(cancel_event)
                total_bytes += len(chunk)
                if total_bytes > max_sheet_bytes:
                    raise RuntimeError("Storyboard exceeded size budget.")
                buf.extend(chunk)
        for ts, tile in slice_storyboard_sheet(bytes(buf), rows, cols, frag_start, frag_dur):
            if start_seconds <= ts <= stop:
                tiles.append((ts, tile))
        if progress_cb:
            progress_cb((idx + 1) / len(windowed))
    if len(tiles) < 2:
        raise RuntimeError("Too few storyboard frames to detect slides.")

    presenter_mask = None
    if options.get("ignore_presenter"):
        presenter_mask = build_presenter_mask(
            tiles,
            location_mode=options.get("presenter_location", "Auto-detect (Face + Motion)"),
            cancel_event=cancel_event,
        )
    # Clamp sensitivity slightly on tiny storyboard tiles to avoid JPEG block noise.
    sb_sensitivity = min(4, max(1, options.get("sensitivity", 5)))
    changed = detect_slide_changes(
        tiles,
        sensitivity=sb_sensitivity,
        deduplicate=True,
        presenter_mask=presenter_mask,
        cancel_event=cancel_event,
        pre_change_seconds=options.get("pre_change_seconds", 0.5),
    )
    if options.get("deduplicate", True) and len(changed) >= 2:
        with tempfile.TemporaryDirectory(prefix="slidenotes-sb-") as sb_dir:
            entries = []
            for i, (ts, img) in enumerate(changed):
                p = Path(sb_dir) / f"sb-{i:04d}.jpg"
                cv2.imwrite(str(p), img, [cv2.IMWRITE_JPEG_QUALITY, 90])
                entries.append((ts, p))
            kept = completed_slides(FrameCollection(entries), presenter_mask, cancel_event)
            kept_ts = {ts for ts, _ in kept.entries}
            slides = [(ts, img) for ts, img in changed if ts in kept_ts]
    else:
        slides = changed
    if not slides:
        raise RuntimeError("No candidate slides found in storyboard.")
    tile_h, tile_w = slides[0][1].shape[:2]
    return slides, info, stream, duration, tile_w, tile_h


def extract_storyboard_candidates(url, start_seconds, end_seconds, options, cancel_event, progress_cb=None):
    """Pass 1: fetch storyboard sheets and locate candidate unique slide timestamps."""
    slides, info, stream, duration, _tw, _th = _fetch_storyboard_slides(
        url, start_seconds, end_seconds, options, cancel_event, progress_cb=progress_cb, require_stream=True
    )
    timestamps = [ts for ts, _ in slides]
    stream_headers = dict(info.get("http_headers") or {})
    stream_headers.update(stream.get("http_headers") or {})
    return (
        timestamps,
        stream["url"],
        stream_headers,
        duration,
        stream.get("ext", "mp4"),
        int(stream.get("width") or 1280),
        int(stream.get("height") or 720),
    )


def extract_storyboard_draft(url, start_seconds, end_seconds, options, cancel_event, progress_cb=None):
    """Fallback: export low-res (~320x180) storyboard slides without touching googlevideo.com."""
    slides, _info, _stream, duration, tile_w, tile_h = _fetch_storyboard_slides(
        url, start_seconds, end_seconds, options, cancel_event, progress_cb=progress_cb, require_stream=False
    )
    entries = []
    for ts, img in slides:
        ok, encoded = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 92])
        if ok:
            entries.append((ts, encoded.tobytes()))
    if not entries:
        raise RuntimeError("Could not encode storyboard slides.")
    return FrameCollection(entries), duration, tile_w, tile_h


def grab_remote_frames(stream_url, http_headers, timestamps, options, cancel_event, progress_cb=None):
    """Pass 2: seek directly to candidate timestamps on the remote 720p stream."""
    if not FFMPEG_PATH:
        raise RuntimeError("FFmpeg was not found.")
    header_args = _ffmpeg_header_args(http_headers)
    max_workers = min(3 if HOSTED else 4, max(1, len(timestamps)))

    def fetch_one(ts):
        _check_cancelled(cancel_event)
        cmd = [
            FFMPEG_PATH, "-v", "error", "-nostdin",
            *header_args,
            "-ss", f"{ts:.3f}",
            "-i", stream_url,
            "-frames:v", "1", "-q:v", "2",
            "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=25)
        except subprocess.TimeoutExpired:
            return None
        if proc.returncode != 0 or not proc.stdout or len(proc.stdout) > 8 * 1024**2:
            return None
        data = proc.stdout
        if options.get("filter_faces") or options.get("trim_borders") or options.get("enable_perspective"):
            frame = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
            if frame is None:
                return None
            if options.get("filter_faces") and is_full_screen_face(frame):
                return "skip"
            processed, changed = detect_slide_crop(
                frame,
                trim_borders=options.get("trim_borders", False),
                enable_perspective=options.get("enable_perspective", False),
            )
            if changed:
                ok, encoded = cv2.imencode(".jpg", processed, [cv2.IMWRITE_JPEG_QUALITY, 94])
                if ok:
                    data = encoded.tobytes()
        return ts, data

    entries = []
    failures = 0
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(fetch_one, ts) for ts in timestamps]
        for idx, future in enumerate(futures, 1):
            _check_cancelled(cancel_event)
            result = future.result()
            if result is None:
                failures += 1
            elif result != "skip":
                entries.append(result)
            if progress_cb:
                progress_cb(idx / len(timestamps))
    if not entries or failures > max(1, int(0.2 * len(timestamps))):
        raise RuntimeError(f"Remote frame seeking incomplete ({failures}/{len(timestamps)} failed).")
    return FrameCollection(entries)


def scan_native(video, folder, start, duration, interval, options, job, progress):
    """Pipe full-size JPEGs, retaining compressed samples and spilling excess to disk."""
    cancel = job["cancel_event"]
    command = [
        FFMPEG_PATH, "-v", "error", "-nostdin", "-protocol_whitelist", "file",
        "-f", "matroska" if video.endswith(".webm") else "mov",
        "-threads", str(min(12, os.cpu_count() or 4)), "-ss", str(start),
        "-i", video, "-t", str(duration), "-map", "0:v:0", "-an", "-sn",
        "-vf", f"fps={1 / interval:g}:round=up", "-q:v", "3", "-threads", "2",
        "-f", "mpjpeg", "pipe:1",
    ]
    entries = []
    ram = 0
    with subprocess.Popen(command, stdout=subprocess.PIPE, bufsize=262144) as proc:
        def samples():
            stream = proc.stdout
            while stream.readline() == b"--ffmpeg\r\n":
                header = stream.readline()
                if not header:
                    return
                if not header.startswith(b"Content-type: image/jpeg"):
                    raise RuntimeError("Unexpected FFmpeg stream")
                size = int(stream.readline().split(b":")[1])
                if stream.readline().strip() or not 0 < size <= 8000000:
                    raise RuntimeError("Invalid JPEG header")
                data = stream.read(size)
                if len(data) != size or stream.read(2) != b"\r\n":
                    raise RuntimeError("Incomplete JPEG")
                yield data

        def filter_sample(data):
            if options["filter_faces"]:
                frame = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
                if is_full_screen_face(frame):
                    return None
            return data

        try:
            for i, data in enumerate(ordered_frames(filter_sample, samples(), cancel)):
                if i % 20 == 0:
                    progress(min(1., i * interval / duration))
                if data is None:
                    continue
                if ram + len(data) > 256 * 1024**2:
                    path = Path(folder) / f"sample-{i}.jpg"
                    path.write_bytes(data)
                    data = path
                else:
                    ram += len(data)
                entries.append((start + i * interval, data))
            if proc.wait(timeout=10):
                raise RuntimeError("FFmpeg scan failed")
        finally:
            if proc.poll() is None:
                proc.kill()
    return FrameCollection(entries)


def extract_frames(
    video_path, output_dir, frame_interval_seconds, progress_callback=None, cancel_event=None, duration_seconds=None, start_seconds=0):


    if not FFMPEG_PATH:
        raise RuntimeError("FFmpeg was not found. Install FFmpeg or add it to PATH.")

    os.makedirs(output_dir, exist_ok=True)
    output_pattern = os.path.join(output_dir, "thumbnail_%06d.jpg")
    command = [
        FFMPEG_PATH,
        "-hide_banner",
        "-loglevel",
        "error",
        "-protocol_whitelist", "file", *_ffprobe_format_args(video_path), "-threads", str(FRAME_WORKERS),
        "-ss", str(start_seconds),
        "-i",
        video_path,
        "-t", str(duration_seconds or 43200),
        "-map", "0:v:0", "-an", "-sn",
        "-vf",
        f"fps={1 / frame_interval_seconds:g}:round=up,scale='min(1280,iw)':'min(720,ih)':force_original_aspect_ratio=decrease",
        "-q:v",
        "3",
        "-progress",
        "pipe:1",
        "-nostats",
        "-start_number",
        "0",
        output_pattern,
    ]
    process = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    recent_output = []

    def read_progress():
        if process.stdout is None:
            return
        for line in process.stdout:
            line = line.strip()
            if "=" not in line:
                recent_output.append(line)
                del recent_output[:-20]
                continue
            key, value = line.split("=", 1)
            if key == "out_time_ms" and duration_seconds and progress_callback:
                try:
                    fraction = min(1.0, int(value) / (duration_seconds * 1_000_000))
                    progress_callback(fraction)
                except ValueError:
                    logger.debug("Ignoring invalid FFmpeg progress value: %s", value)

    reader = threading.Thread(target=read_progress, daemon=True)
    reader.start()
    try:
        while process.poll() is None:
            if cancel_event is not None and cancel_event.wait(0.25):
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                raise ProcessingCancelled("Processing was cancelled.")
        reader.join()
        if process.returncode:
            detail = "\n".join(recent_output).strip() or "No FFmpeg error details were provided."
            raise RuntimeError(f"FFmpeg failed to extract thumbnails: {detail}")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        reader.join(timeout=1)
        if process.stdout:
            process.stdout.close()

    entries = [
        (start_seconds + i * frame_interval_seconds, path)
        for i, path in enumerate(sorted(Path(output_dir).glob("thumbnail_*.jpg")))
    ]
    return FrameCollection(entries)

_face_local = threading.local()


def is_full_screen_face(frame):
    # CascadeClassifier keeps mutable scratch buffers. Never share it across workers.
    if not hasattr(_face_local, "detector"):
        _face_local.detector = load_face_cascade()
    if _face_local.detector is None:
        return False
    gray = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (320, 180))
    return len(_face_local.detector.detectMultiScale(gray, 1.12, 6, minSize=(78, 78))) > 0

def detect_slide_crop(frame, trim_borders=True, enable_perspective=False):
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    h, w = gray.shape
    if enable_perspective:
        contours, _ = cv2.findContours(cv2.Canny(gray, 50, 150), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for contour in sorted(contours, key=cv2.contourArea, reverse=True):
            if cv2.contourArea(contour) < .55*w*h:
                break
            quad = cv2.approxPolyDP(contour, .02*cv2.arcLength(contour, True), True)
            if len(quad)==4 and cv2.isContourConvex(quad):
                pts = quad.reshape(4,2).astype(np.float32)
                pts = np.roll(pts, -pts.sum(axis=1).argmin(), axis=0)
                if pts[1,0] < pts[-1,0]:
                    pts = pts[[0,3,2,1]]
                target = np.float32([[0,0],[w-1,0],[w-1,h-1],[0,h-1]])
                return cv2.warpPerspective(frame, cv2.getPerspectiveTransform(pts,target), (w,h)), True
    if trim_borders:
        x,y,cw,ch = cv2.boundingRect(cv2.threshold(gray, 15, 255, cv2.THRESH_BINARY)[1])
        if cw >= .7*w and ch >= .7*h:
            return frame[y:y+ch,x:x+cw], True
    return frame, False

def build_presenter_mask(


    frames, location_mode="auto", analysis_size=(640, 360), cancel_event=None
):
    """Constructs a binary mask of the presenter / webcam region to ignore its motion.
    
    Combines:
    1. Face detection via Haar cascade across sampled frames.
    2. Temporal motion frequency analysis (identifies corner regions that move continuously).
    3. Manual corner override if chosen by the user.
    """
    w, h = analysis_size
    mask = np.zeros((h, w), dtype=np.uint8)

    mode = location_mode.lower()
    if "none" in mode:
        return mask

    # Manual corner overrides
    if "bottom-right" in mode:
        mask[int(h * 0.50) :, int(w * 0.65) :] = 255
        return mask
    elif "top-right" in mode:
        mask[: int(h * 0.50), int(w * 0.65) :] = 255
        return mask
    elif "bottom-left" in mode:
        mask[int(h * 0.50) :, : int(w * 0.35)] = 255
        return mask
    elif "top-left" in mode:
        mask[: int(h * 0.50), : int(w * 0.35)] = 255
        return mask

    # Auto-detection mode:
    # 1. Face detection across sampled frames
    sample_indices = np.linspace(0, len(frames) - 1, min(len(frames), 25), dtype=int)
    face_counts = np.zeros((h, w), dtype=np.float32)

    for idx in sample_indices:
        _check_cancelled(cancel_event)
        frame = frames[idx][1]
        fh, fw = frame.shape[:2]
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        min_s = max(20, int(min(fw, fh) * 0.03))
        max_s = int(min(fw, fh) * 0.50)
        if FACE_CASCADE is not None:
            faces = FACE_CASCADE.detectMultiScale(
                gray,
                scaleFactor=1.1,
                minNeighbors=4,
                minSize=(min_s, min_s),
                maxSize=(max_s, max_s),
            )
            for (x, y, fw_box, fh_box) in faces:
                pad_x = int(fw_box * 0.55)
                pad_y_top = int(fh_box * 0.45)
                pad_y_bot = int(fh_box * 0.90)
                x1 = int(max(0, x - pad_x) * w / fw)
                y1 = int(max(0, y - pad_y_top) * h / fh)
                x2 = int(min(fw, x + fw_box + pad_x) * w / fw)
                y2 = int(min(fh, y + fh_box + pad_y_bot) * h / fh)
                face_counts[y1:y2, x1:x2] += 1

    if len(sample_indices) >= 3:
        mask[face_counts >= max(2,len(sample_indices)*.3)] = 255
        previous = None
        motion = np.zeros_like(face_counts)
        for i in sample_indices:
            _check_cancelled(cancel_event)
            gray = cv2.resize(cv2.cvtColor(frames[i][1],cv2.COLOR_BGR2GRAY), (w,h))
            if previous is not None:
                motion += cv2.absdiff(previous,gray) > 22
            previous = gray
        for x in (0,w*3//4):
            for y in (0,h*2//3):
                region = motion[y:y+h//3,x:x+w//4]
                if region.mean() > max(.12*len(sample_indices), 3*motion.mean()):
                    mask[y:y+h//3,x:x+w//4] = 255
    return mask

def frame_change_score(previous, current, presenter_mask=None):


    """Computes a difference score between frames sensitive to small text/image changes.
    
    Operates at 640x360 resolution with optional presenter masking to eliminate presenter
    talking motion while picking up even single lines of text, bullets, or diagram updates.
    """
    return _change(_small_gray(previous), _small_gray(current), presenter_mask)


def _small_gray(frame):
    return cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (640, 360))


def _change(previous_small, current_small, presenter_mask):
    difference = cv2.absdiff(previous_small, current_small)

    if presenter_mask is not None and np.any(presenter_mask):
        difference[presenter_mask > 0] = 0

    mad = float(cv2.mean(difference)[0]) / 255.0
    sig_pixels = cv2.countNonZero(cv2.compare(difference, 18, cv2.CMP_GT)) / difference.size
    return mad + 3.5 * sig_pixels


def are_slides_duplicate(slide1, slide2, presenter_mask=None, max_diff=0.0020):
    """Returns True if two slide frames are visually identical within threshold."""
    return frame_change_score(slide1, slide2, presenter_mask=presenter_mask) < max_diff


def is_near_black_frame(frame):
    """Rejects near-black transition frames without excluding dark presentation slides."""
    gray = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    sample = cv2.resize(gray, (160, 90))
    return float(np.mean(sample)) < 10 and float(np.percentile(sample, 99.9)) < 25


def detect_slide_changes(
    frames,
    sensitivity=5,
    deduplicate=True,
    presenter_mask=None,
    cancel_event=None,
    pre_change_seconds=2,
):
    """Keep stable runs, with checkpoints for uninterrupted writing or scrolling."""
    if not frames:
        return []
    threshold = {1: .12, 2: .05, 3: .018, 4: .007, 5: .002}[sensitivity]
    selected = []
    previous_capture = None
    seen = set()

    # Most captures are within two seconds of the current sample.
    recent = {}
    def prepare(i):
        if isinstance(frames, FrameCollection) and isinstance(frames.entries[i][1], bytes):
            timestamp, data = frames.entries[i]
            gray = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_REDUCED_GRAYSCALE_2)
            return timestamp, gray, cv2.resize(gray, (640, 360))
        timestamp, frame = frames[i]
        return timestamp, frame, _small_gray(frame)

    def capture(index):
        nonlocal previous_capture
        timestamp, frame, gray = recent[index] if index in recent else prepare(index)
        if is_near_black_frame(frame):
            return
        if deduplicate:
            small = gray.copy()
            if presenter_mask is not None:
                small[presenter_mask > 0] = 0
            fingerprint = hashlib.sha256(small).digest()
            if fingerprint in seen:
                return
            seen.add(fingerprint)
            if previous_capture is not None and _change(previous_capture, gray, presenter_mask) < .0015:
                return
        previous_capture = gray
        selected.append(index)

    start = 0
    times = []
    previous = anchor = None
    last_capture = -float("inf")
    for i, prepared in enumerate(ordered_frames(prepare, range(len(frames)), cancel_event)):
        t, frame, current = prepared
        recent[i] = prepared
        recent.pop(i-6, None)
        times.append(t)
        if previous is None:
            anchor = previous = current
            continue
        delta = _change(previous, current, presenter_mask)
        changed = delta >= threshold
        if not changed and t - times[start] >= 5:
            changed = _change(anchor, current, presenter_mask) >= threshold * 2
        if changed:
            # Two matching samples indicate a pause. Skip isolated transition frames.
            if i - start >= 2 or start == 0:
                target = t - pre_change_seconds
                capture(min(range(start, i), key=lambda k: abs(times[k] - target)))
                last_capture = times[i-1]
            elif times[i-1] - last_capture >= 10:
                capture(i-1)
                last_capture = times[i-1]
            start, anchor = i, current
        previous = current
    capture(len(frames)-1)
    if isinstance(frames, FrameCollection):
        return FrameCollection([frames.entries[i] for i in selected])
    return [frames[i] for i in selected]


def completed_slides(frames, presenter_mask=None, cancel_event=None):
    """Keep the final state before substantial replacement of existing ink."""
    if len(frames) < 2:
        return frames

    def detail(index):
        _check_cancelled(cancel_event)
        gray = cv2.cvtColor(frames[index][1], cv2.COLOR_BGR2GRAY)
        gray = cv2.resize(gray, (640, 360))
        mask = cv2.absdiff(gray, cv2.GaussianBlur(gray, (13, 13), 3)) > 40
        mask[:12] = mask[-12:] = False
        mask[:, :12] = mask[:, -12:] = False
        if presenter_mask is not None:
            mask[presenter_mask > 0] = False
        return mask

    # Ignore recurring borders, branding and headers shared by different pages.
    common = np.zeros((360, 640), dtype=bool)
    if len(frames) >= 6:
        sample = np.linspace(0, len(frames)-1, min(30, len(frames)), dtype=int)
        common = np.mean([detail(i) for i in sample], axis=0) > .65

    def changes(a, b):
        overlap = np.count_nonzero(a & b)
        return (1 - overlap / max(1, np.count_nonzero(a)),
                1 - overlap / max(1, np.count_nonzero(b)))

    chosen, fingerprints = [], []
    def keep(index, mask):
        # Retain the original position on revisits to an identical page.
        packed = np.packbits(mask)
        ink = np.count_nonzero(mask)
        for old, old_ink in fingerprints:
            if min(ink,old_ink) < .93 * max(ink,old_ink):
                continue
            different = cv2.norm(old, packed, cv2.NORM_HAMMING)
            overlap = (ink + old_ink - different) / 2
            if overlap > .93 * max(ink, old_ink):
                return
        chosen.append(frames.entries[index])
        fingerprints.append((packed, ink))

    prev = detail(0) & ~common
    start = 0
    for i, ink in enumerate(ordered_frames(detail, range(1, len(frames)), cancel_event), 1):
        current = ink & ~common
        loss, gain = changes(prev, current)
        if loss > .50 and gain > .18 and prev.sum() > 100 and current.sum() > 100:
            keep(i-1, prev)
            start = i
        prev = current
    # A single dark outro after an otherwise bright lecture is usually a logo.
    final = frames[-1][1]
    dark_outro = (len(frames) > 10 and start == len(frames)-1 and
                  np.mean(final) < 18 and np.mean(frames[-2][1]) > 160)
    if not dark_outro or not chosen:
        keep(len(frames)-1, prev)
    return FrameCollection(chosen)


def format_timestamp(seconds):
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    second_value = float(seconds % 60)
    secs = (
        f"{int(second_value):02d}"
        if second_value.is_integer()
        else f"{second_value:04.1f}"
    )
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs}"
    return f"{minutes:02d}:{secs}"


def extract_ocr_parallel(image_paths, cancel_event=None, progress_cb=None, gemini_key="", gemini_model=""):
    """Run OCR concurrently across slide images in exact input order.

    Uses Tesseract locally by default. If GEMINI_API_KEY is configured (env var
    or Streamlit Secrets), uses Gemini Vision REST API for better math and
    handwriting accuracy, falling back to Tesseract if an individual request fails.
    """
    if not image_paths:
        return []
    gemini_key = (gemini_key or os.environ.get("GEMINI_API_KEY", "")).strip()
    gemini_model = (gemini_model or os.environ.get("GEMINI_OCR_MODEL", "gemini-2.0-flash")).strip() or "gemini-2.0-flash"
    # Keep OCR subprocess count conservative on hosted Streamlit containers (~1 GB RAM).
    default_cap = 2 if HOSTED and not gemini_key else (4 if gemini_key else 6)
    env_cap = os.environ.get("SLIDENOTES_OCR_WORKERS", "").strip()
    cap = int(env_cap) if env_cap.isdigit() and int(env_cap) > 0 else default_cap
    workers = min(cap, max(1, os.cpu_count() or 2))

    def read_text(path):
        _check_cancelled(cancel_event)
        if gemini_key:
            try:
                return _ocr_image_gemini(path, gemini_key, model=gemini_model)
            except Exception as err:
                logger.warning("Gemini OCR failed for %s, falling back to Tesseract: %s", path, err)
        with Image.open(path) as slide:
            return pytesseract.image_to_string(slide).strip()

    results = [None] * len(image_paths)
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {pool.submit(read_text, p): idx for idx, p in enumerate(image_paths)}
        for future in future_map:
            _check_cancelled(cancel_event)
            idx = future_map[future]
            results[idx] = future.result()
            done += 1
            if progress_cb:
                progress_cb(done, len(image_paths))
    return results


def export_parts(entries, folder, ocr, job, single=False, gemini_key="", gemini_model=""):
    """Export contiguous groups and keep only one group of JPEGs in RAM."""
    parts, previews = [], []
    count = len(entries)
    size = max(1, count) if single else SLIDES_PER_PART
    for offset in range(0, count, size):
        number = len(parts) + 1
        saved = []
        for idx, (timestamp, source) in enumerate(entries[offset:offset + size]):
            _check_cancelled(job["cancel_event"])
            image = folder / f"slide-{len(previews) + idx + 1:05d}.jpg"
            if isinstance(source, bytes):
                image.write_bytes(source)
            else:
                shutil.copyfile(source, image)
            saved.append((timestamp, image))
        if ocr:
            def ocr_progress(done, total, base=len(previews), part_no=number):
                _update_job(job, progress=(base + done) / count,
                            message=f"Part {part_no} · OCR {base + done:,} / {count:,} slides")
            notes_list = extract_ocr_parallel(
                [img for _, img in saved], job["cancel_event"], ocr_progress,
                gemini_key=gemini_key, gemini_model=gemini_model,
            )
        else:
            notes_list = [""] * len(saved)
        rows = []
        for (timestamp, image), notes in zip(saved, notes_list):
            _check_cancelled(job["cancel_event"])
            previews.append((timestamp, image, notes))
            rows.append((timestamp, image.read_bytes(), notes))
            if not ocr:
                _update_job(job, progress=len(previews)/count,
                            message=f"Part {number} · {len(previews):,} / {count:,} slides")
        stem = "slides" if count <= size else f"slides-part-{number:03d}"
        ppt = folder / f"{stem}.pptx"
        pdf = folder / f"{stem}.pdf"
        _check_cancelled(job["cancel_event"])
        ppt.write_bytes(create_ppt(rows))
        _check_cancelled(job["cancel_event"])
        pdf.write_bytes(create_pdf(rows))
        parts.append((offset + 1, len(previews), ppt, pdf))
    return previews, parts


def _add_hyperlink(paragraph, text, url):
    """Append a clickable external hyperlink to a python-docx paragraph."""
    part = paragraph.part
    r_id = part.relate_to(url, RT.HYPERLINK, is_external=True)
    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.set(qn("r:id"), r_id)
    new_run = OxmlElement("w:r")
    r_pr = OxmlElement("w:rPr")
    color = OxmlElement("w:color")
    color.set(qn("w:val"), "087361")
    r_pr.append(color)
    underline = OxmlElement("w:u")
    underline.set(qn("w:val"), "single")
    r_pr.append(underline)
    new_run.append(r_pr)
    t_elem = OxmlElement("w:t")
    t_elem.text = text
    new_run.append(t_elem)
    hyperlink.append(new_run)
    paragraph._p.append(hyperlink)


def create_docx(slide_texts, source_url=None, title="SlideNotes — Extracted Slide Text"):
    """Build a single editable Word document containing text from all unique slides."""
    doc = Document()
    heading = doc.add_heading(title, level=0)
    for run in heading.runs:
        run.font.color.rgb = RGBColor(0x16, 0x3D, 0x34)

    meta = doc.add_paragraph()
    meta_text = f"{len(slide_texts)} slide{'s' if len(slide_texts) != 1 else ''}"
    meta_run = meta.add_run(meta_text)
    meta_run.font.size = Pt(10)
    meta_run.font.color.rgb = RGBColor(0x52, 0x69, 0x62)
    clean_source = None
    if source_url and not str(source_url).startswith("upload:"):
        try:
            clean_source = _validate_youtube_url(source_url)
            meta.add_run("  ·  ").font.color.rgb = RGBColor(0x52, 0x69, 0x62)
            _add_hyperlink(meta, clean_source, clean_source)
        except ValueError:
            clean_source = None

    for idx, (timestamp, _image, notes) in enumerate(slide_texts, 1):
        ts_str = format_timestamp(timestamp)
        sh = doc.add_heading(f"Slide {idx} — {ts_str}", level=2)
        for run in sh.runs:
            run.font.color.rgb = RGBColor(0x08, 0x73, 0x61)
        if clean_source:
            link_p = doc.add_paragraph()
            link_p.paragraph_format.space_before = Pt(0)
            link_p.paragraph_format.space_after = Pt(4)
            _add_hyperlink(link_p, f"Watch from {ts_str}", f"{clean_source}&t={int(timestamp)}s")
        cleaned = (notes or "").strip()
        if cleaned:
            blank_run = False
            for line in cleaned.splitlines():
                stripped = line.strip()
                if not stripped:
                    blank_run = True
                    continue
                para = doc.add_paragraph(stripped)
                para.paragraph_format.space_before = Pt(6 if blank_run else 0)
                para.paragraph_format.space_after = Pt(2)
                blank_run = False
        else:
            empty_p = doc.add_paragraph()
            empty_run = empty_p.add_run("No readable text detected on this slide.")
            empty_run.italic = True
            empty_run.font.color.rgb = RGBColor(0x6E, 0x7F, 0x7A)

    output = io.BytesIO()
    doc.save(output)
    return output.getvalue()


def create_ppt(slide_texts):
    presentation = Presentation()
    presentation.slide_width = Inches(13.333)
    slide_width = presentation.slide_width
    slide_height = presentation.slide_height
    margin = Inches(0.35)
    available_width = slide_width - 2 * margin
    available_height = slide_height - 2 * margin

    for timestamp, image_bytes, notes in slide_texts:
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        slide.notes_slide.notes_text_frame.text = format_timestamp(timestamp) + "\n" + notes
        image = Image.open(io.BytesIO(image_bytes))
        image_ratio = image.width / image.height
        picture_width = available_width
        picture_height = int(picture_width / image_ratio)
        if picture_height > available_height:
            picture_height = available_height
            picture_width = int(picture_height * image_ratio)
        slide.shapes.add_picture(
            io.BytesIO(image_bytes),
            int((slide_width - picture_width) / 2),
            int((slide_height - picture_height) / 2),
            width=picture_width,
            height=picture_height,
        )

    output = io.BytesIO()
    presentation.save(output)
    return output.getvalue()


def create_pdf(slide_texts):
    page_width, page_height = 960, 564
    margin = 24
    output = io.BytesIO()
    pdf = canvas.Canvas(output, pagesize=(page_width, page_height))

    for timestamp, image_bytes, notes in slide_texts:
        image = Image.open(io.BytesIO(image_bytes))
        image_width, image_height = image.size
        scale = min(
            (page_width - 2 * margin) / image_width,
            (page_height - 2 * margin) / image_height,
        )
        draw_width = image_width * scale
        draw_height = image_height * scale
        pdf.drawImage(
            ImageReader(io.BytesIO(image_bytes)),
            (page_width - draw_width) / 2,
            (page_height - draw_height) / 2,
            width=draw_width,
            height=draw_height,
        )
        pdf.drawString(24, 8, format_timestamp(timestamp))
        if notes:
            layer = pdf.beginText(24, page_height - 24)
            layer.setTextRenderMode(3)
            layer.setFont("Helvetica", 3)
            layer.textLines(notes)
            pdf.drawText(layer)
        pdf.showPage()
    pdf.save()
    return output.getvalue()


def _process_video_job(url, options, job):
    timings = {}
    stage_started = time.monotonic()
    stage = "validating the video URL"

    def set_stage(name):
        nonlocal stage, stage_started
        if stage:
            timings[stage] = timings.get(stage, 0) + time.monotonic() - stage_started
        stage = name
        stage_started = time.monotonic()
        _update_job(job, stage=stage, progress=None, message="")

    def download_progress(details):
        if details["status"] == "downloading":
            total = details.get("total")
            message = (
                f"{details['downloaded'] / 1024**2:.1f} MB"
                + (f" / {total / 1024**2:.1f} MB" if total else " downloaded")
            )
            speed = details.get("speed")
            eta = details.get("eta")
            if speed:
                message += f" · {speed / 1024**2:.2f} MB/s"
            if eta is not None:
                message += f" · ETA {int(eta)}s"
            _update_job(
                job,
                progress=details.get("percent"),
                message=message,
            )


    exports = None
    semaphore_acquired = False
    try:
        while not JOB_SEMAPHORE.acquire(timeout=0.25):
            _check_cancelled(job["cancel_event"])
            _update_job(job, stage="waiting for another processing job")
        semaphore_acquired = True
        _check_cancelled(job["cancel_event"])
        if not FFMPEG_PATH:
            raise RuntimeError("FFmpeg was not found. Install FFmpeg and restart the app.")

        with tempfile.TemporaryDirectory(prefix="yt-slide-job-") as temp_dir:
            upload = options.pop("upload", None)
            draft_mode = bool(options.get("storyboard_draft_only", False)) and upload is None and not url.startswith("upload:")
            include_video = bool(options.get("include_video", False)) and upload is None and not url.startswith("upload:") and not draft_mode
            want_docx = bool(options.get("export_docx", False))
            should_ocr = bool(options.get("extract_ocr", False) or want_docx)
            use_storyboard = (
                upload is None
                and not url.startswith("upload:")
                and bool(options.get("fast_storyboard", False))
                and bool(options.get("deduplicate", True))
                and not include_video
                and not draft_mode
            )
            source_size = ""
            video_path = None
            duration = None
            interval = options["frame_interval"]
            unique_slides = None
            presenter_mask = None
            draft_note = ""

            if draft_mode:
                set_stage("building storyboard draft preview")
                def draft_progress(fraction):
                    _update_job(job, progress=fraction, message=f"{fraction * 100:.0f}% of storyboard read")
                unique_slides, duration, tw, th = extract_storyboard_draft(
                    url, options.get("start_seconds", 0), options.get("end_seconds", 0),
                    options, job["cancel_event"], progress_cb=draft_progress,
                )
                source_size = f"{tw} × {th} storyboard draft · "
                if options.get("include_video", False):
                    draft_note = " (video download needs 720p worker or local mode)"

            if use_storyboard:
                try:
                    set_stage("scanning storyboard thumbnails")
                    def sb_progress(fraction):
                        _update_job(job, progress=fraction, message=f"{fraction * 100:.0f}% of storyboard read")
                    (
                        sb_timestamps, stream_url, stream_headers, duration,
                        _stream_ext, width, height,
                    ) = extract_storyboard_candidates(
                        url, options.get("start_seconds", 0), options.get("end_seconds", 0),
                        options, job["cancel_event"], progress_cb=sb_progress,
                    )
                    set_stage(f"capturing {len(sb_timestamps)} 720p slides")
                    def grab_progress(fraction):
                        _update_job(job, progress=fraction, message=f"{fraction * 100:.0f}% of slides fetched")
                    unique_slides = grab_remote_frames(
                        stream_url, stream_headers, sb_timestamps, options,
                        job["cancel_event"], progress_cb=grab_progress,
                    )
                    if options["ignore_presenter"]:
                        presenter_mask = build_presenter_mask(
                            unique_slides,
                            location_mode=options["presenter_location"],
                            cancel_event=job["cancel_event"],
                        )
                    if len(unique_slides) >= 2:
                        unique_slides = completed_slides(unique_slides, presenter_mask, job["cancel_event"])
                    if not unique_slides:
                        raise RuntimeError("No slides remained after storyboard capture.")
                    source_size = f"{width} × {height} source (fast storyboard) · "
                except ProcessingCancelled:
                    raise
                except Exception as sb_err:
                    logger.warning("Storyboard fast path fell back to full scan: %s", sb_err)
                    unique_slides = None
                    presenter_mask = None
                    source_size = ""

            if unique_slides is None:
                if upload is not None:
                    set_stage("checking uploaded recording")
                    video_path = str(Path(temp_dir) / "source.mp4")
                    Path(video_path).write_bytes(upload.getbuffer())
                    del upload
                    probe = subprocess.run([
                        shutil.which("ffprobe") or str(Path(FFMPEG_PATH).with_name("ffprobe.exe")),
                        "-v", "error", "-protocol_whitelist", "file", "-f", "mov",
                        "-show_entries", "format=duration", "-of", "csv=p=0", video_path
                    ], capture_output=True, timeout=20, check=True)
                    duration = float(probe.stdout)
                else:
                    set_stage("downloading native 720p video" + (" with audio" if include_video else ""))
                    video_path, duration = download_video(
                        url, download_progress, job["cancel_event"], temp_dir,
                        include_audio=include_video,
                    )

                if not url.startswith("upload:"):
                    probe = subprocess.run([
                        shutil.which("ffprobe") or str(Path(FFMPEG_PATH).with_name("ffprobe.exe")),
                        "-v", "error", "-protocol_whitelist", "file",
                        *_ffprobe_format_args(video_path),
                        "-select_streams", "v:0", "-show_entries", "stream=width,height",
                        "-of", "csv=p=0", video_path
                    ], capture_output=True, timeout=20, check=True)
                    width, height = map(int, probe.stdout.strip().split(b",")[:2])
                    if height < 240:
                        raise ValueError("No usable video resolution was returned by YouTube.")
                    source_size = f"{width} × {height} source · "
                start = options.get("start_seconds", 0)
                duration, interval = plan_scan(
                    duration, start, options.get("end_seconds", 0),
                    options["frame_interval"], shutil.disk_usage(temp_dir).free,
                )
                set_stage(f"scanning {format_timestamp(duration)} at {interval:g}s intervals")
                thumbnail_dir = os.path.join(temp_dir, "thumbnails")

                def extraction_progress(fraction):
                    _update_job(
                        job,
                        progress=fraction,
                        message=f"{fraction * 100:.0f}% of the video scanned",
                    )

                native = (source_size and width <= 1280 and not options["trim_borders"]
                          and not options["enable_perspective"] and options["deduplicate"]
                          and not video_path.endswith(".mkv"))
                if native:
                    slide_candidates = scan_native(video_path, temp_dir, start, duration, interval,
                                                   options, job, extraction_progress)
                else:
                    frames = extract_frames(
                        video_path,
                        thumbnail_dir,
                        interval,
                        start_seconds=start,
                        progress_callback=extraction_progress,
                        cancel_event=job["cancel_event"],
                        duration_seconds=duration,
                    )
                    if not frames:
                        raise RuntimeError("FFmpeg did not extract any frames from this video.")

                    set_stage("filtering sampled frames")
                    processed_dir = Path(temp_dir) / "processed"
                    processed_dir.mkdir()
                    candidate_entries = []
                    total_frames = len(frames)
                    def process_frame(index):
                        _check_cancelled(job["cancel_event"])
                        timestamp, frame = frames[index]
                        if options["filter_faces"] and is_full_screen_face(frame):
                            return None
                        processed_frame, _ = detect_slide_crop(
                            frame,
                            trim_borders=options["trim_borders"],
                            enable_perspective=options["enable_perspective"],
                        )
                        processed_path = processed_dir / f"frame_{index:06d}.jpg"
                        if not cv2.imwrite(
                            str(processed_path),
                            processed_frame,
                            [cv2.IMWRITE_JPEG_QUALITY, 92],
                        ):
                            raise RuntimeError(f"Could not save processed frame {processed_path}.")
                        Path(frames.entries[index][1]).unlink(missing_ok=True)
                        return timestamp, processed_path

                    prepared = ordered_frames(process_frame, range(total_frames), job["cancel_event"])
                    for index, entry in enumerate(prepared):
                        if entry is not None:
                            candidate_entries.append(entry)
                        if index % 20 == 0 or index == total_frames - 1:
                            _update_job(
                                job,
                                progress=(index + 1) / total_frames,
                                message=f"{index + 1:,} / {total_frames:,} frames",
                            )

                    slide_candidates = FrameCollection(candidate_entries)
                if not slide_candidates:
                    raise RuntimeError("No frames remained after filtering full-screen faces.")

                if options["ignore_presenter"]:
                    set_stage("analyzing presenter / webcam zone")
                    presenter_mask = build_presenter_mask(
                        slide_candidates,
                        location_mode=options["presenter_location"],
                        cancel_event=job["cancel_event"],
                    )

                set_stage("detecting unique slide changes")
                unique_slides = detect_slide_changes(
                    slide_candidates,
                    sensitivity=options["sensitivity"],
                    deduplicate=True,
                    presenter_mask=presenter_mask,
                    cancel_event=job["cancel_event"],
                    pre_change_seconds=options["pre_change_seconds"],
                )
                if options["deduplicate"]:
                    set_stage("selecting completed slides")
                    unique_slides = completed_slides(unique_slides, presenter_mask, job["cancel_event"])
                if not unique_slides:
                    raise RuntimeError("No unique slides detected.")

            set_stage("building PowerPoint and PDF" + (" with OCR" if should_ocr else ""))
            exports = tempfile.TemporaryDirectory(prefix="slidenotes-exports-")
            exports_dir = Path(exports.name)
            slide_texts, parts = export_parts(
                unique_slides.entries, exports_dir, should_ocr, job,
                single=options["deduplicate"],
                gemini_key=options.get("gemini_key", ""),
                gemini_model=options.get("gemini_model", ""),
            )
            docx_path = None
            if want_docx:
                set_stage("building Word text notes")
                docx_path = exports_dir / "slides.docx"
                docx_path.write_bytes(create_docx(slide_texts, source_url=url))
            saved_video = None
            if include_video and video_path and Path(video_path).is_file():
                set_stage("saving video file")
                ext = Path(video_path).suffix.lower()
                if ext not in (".mp4", ".webm"):
                    ext = ".mp4"
                saved_video = exports_dir / f"video{ext}"
                shutil.move(video_path, saved_video)
            _check_cancelled(job["cancel_event"])
            timings[stage] = timings.get(stage, 0) + time.monotonic() - stage_started
            stage = None
            sample_label = (
                "storyboard draft"
                if "storyboard draft" in source_size
                else ("storyboard → 720p" if "fast storyboard" in source_size else f"sampled every {interval:g}s")
            )
            is_fallback = "storyboard draft" in source_size
            _update_job(
                job,
                status="complete",
                progress=1.0,
                message=f"{source_size}{len(slide_texts)} slides exported · {sample_label}.{draft_note}",
                result={
                    "url": url,
                    "slide_texts": slide_texts,
                    "parts": parts,
                    "docx": docx_path,
                    "video": saved_video,
                    "exports": exports,
                    "timings": timings,
                    "duration": duration,
                    "is_fallback": is_fallback,
                    "browser_url": _browser_capture_url(url) if is_fallback else None,
                },
            )
            exports = None  # Session now owns the temporary files.
    except ProcessingCancelled:
        _update_job(job, status="cancelled", message="Processing cancelled.")
    except (youtube_dl.utils.DownloadError, youtube_dl.utils.ExtractorError) as error:
        logger.warning("yt-dlp failed while %s: %s", stage, error)
        reason = str(error).lower()
        blocked = any(token in reason for token in ("bot", "sign in", "only images are available", "403", "format"))
        if blocked and not url.startswith("upload:") and not options.get("storyboard_draft_only", False):
            # Fall back automatically to low-res storyboard draft so visitors still get slides instead of 403.
            try:
                set_stage("building storyboard draft fallback")
                def fb_progress(fraction):
                    _update_job(job, progress=fraction, message=f"{fraction * 100:.0f}% of storyboard read")
                draft_slides, draft_duration, tw, th = extract_storyboard_draft(
                    url, options.get("start_seconds", 0), options.get("end_seconds", 0),
                    options, job["cancel_event"], progress_cb=fb_progress,
                )
                should_ocr = bool(options.get("extract_ocr", False) or options.get("export_docx", False))
                exports = tempfile.TemporaryDirectory(prefix="slidenotes-exports-")
                exports_dir = Path(exports.name)
                slide_texts, parts = export_parts(
                    draft_slides.entries, exports_dir, should_ocr, job,
                    single=options.get("deduplicate", True),
                    gemini_key=options.get("gemini_key", ""),
                    gemini_model=options.get("gemini_model", ""),
                )
                docx_path = None
                if options.get("export_docx", False):
                    docx_path = exports_dir / "slides.docx"
                    docx_path.write_bytes(create_docx(slide_texts, source_url=url))
                timings[stage] = timings.get(stage, 0) + time.monotonic() - stage_started
                stage = None
                video_note = " Video download requires Browser Capture or local mode." if options.get("include_video", False) else ""
                _update_job(
                    job,
                    status="complete",
                    progress=1.0,
                    message=(
                        f"{tw} × {th} storyboard draft · {len(slide_texts)} slides exported "
                        f"(full 720p blocked on this cloud IP — use Browser Capture or Upload MP4 for sharp 720p).{video_note}"
                    ),
                    result={
                        "url": url,
                        "slide_texts": slide_texts,
                        "parts": parts,
                        "docx": docx_path,
                        "video": None,
                        "exports": exports,
                        "timings": timings,
                        "duration": draft_duration,
                        "is_fallback": True,
                        "browser_url": _browser_capture_url(url),
                    },
                )
                exports = None
                return
            except ProcessingCancelled:
                raise
            except Exception as fb_err:
                logger.warning("Storyboard draft fallback also failed: %s", fb_err)
        if "bot" in reason or "sign in" in reason:
            detail = "YouTube requires sign-in from this cloud IP. Use Browser Capture, Upload MP4, or enable the optional local worker queue."
        elif "only images are available" in reason:
            detail = "YouTube only exposed storyboard thumbnails to this cloud IP. Use Browser Capture or Upload MP4 for full 720p."
        elif "403" in reason:
            detail = "YouTube denied access to the video stream (403). Use Browser Capture, Upload MP4, or enable the optional local worker queue."
        elif "format" in reason:
            detail = "YouTube did not expose a playable video format to this cloud IP. Use Browser Capture, Upload MP4, or enable SLIDENOTES_QUEUE=1."
        elif "429" in reason:
            detail = "YouTube is limiting requests. Please try again later."
        else:
            detail = "YouTube could not deliver this video directly. Use Browser Capture or Upload MP4."
        fallback_url = _browser_capture_url(url) if not url.startswith("upload:") else None
        _update_job(job, status="error", message=detail, fallback_url=fallback_url)
    except Exception as error:
        logger.exception("Video processing failed while %s", stage)
        detail = str(error) if isinstance(error, ValueError) or not HOSTED else "Try a shorter MP4 upload. Some YouTube videos are unavailable from this server."
        _update_job(job, status="error", message=f"Failed while {stage}. {detail}")
    finally:
        if stage:
            timings[stage] = timings.get(stage, 0) + time.monotonic() - stage_started
        _update_job(job, timings=timings)
        if semaphore_acquired:
            JOB_SEMAPHORE.release()
        if exports is not None:
            exports.cleanup()


def _browser_capture_url(url=""):
    """Build the GitHub Pages Browser Capture URL, pre-filling ?video=<id> when valid."""
    base = _config_value("SLIDENOTES_BROWSER_URL", "https://shanu1110.github.io/yt-slide/")
    if url and not str(url).startswith("upload:"):
        try:
            vid = _validate_youtube_url(url).split("=")[-1]
            return base + ("&" if "?" in base else "?") + f"video={vid}"
        except ValueError:
            pass
    return base


def _trigger_browser_redirect(browser_url, job_id):
    """Attempt a one-time seamless handoff to Browser Capture on fallback."""
    if st.session_state.get("redirected_job_id") == job_id:
        return
    st.session_state["redirected_job_id"] = job_id
    import json
    import streamlit.components.v1 as components
    safe_url = json.dumps(browser_url)
    components.html(
        f"<script>try{{window.open({safe_url}, '_blank', 'noopener');}}catch(e){{}}</script>",
        height=0,
    )


def main():
    st.session_state.setdefault("processed_url", None)
    st.session_state.setdefault("slide_texts", None)
    st.session_state.setdefault("video_job", None)

    from slidenotes import interface
    st.set_page_config(page_title="SlideNotes", page_icon=":material/layers:", layout="wide")
    st.html(Path(__file__).with_name("assets") / "style.css")
    interface.header()
    with st.container(key="workspace"):
        source = interface.sources()
        if source == "Instagram":
            render_instagram(st)
        else:
            render_video(source)
    interface.footer()


def render_video(source):
    upload = None
    if source == "Upload MP4":
        upload = st.file_uploader("Choose a recording", type=["mp4"])
        youtube_url = "upload:" + upload.file_id if upload else ""
    else:
        default_url = st.query_params.get("video", "")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{11}", default_url):
            default_url = ""
        youtube_url = st.text_input(
            "YouTube link", value=f"https://youtu.be/{default_url}" if default_url else "",
            icon=":material/link:", placeholder="Paste a public YouTube video link",
            help=f"Choose a tutorial with a 720p stream. Up to {MAX_DOWNLOAD_BYTES // 1024**3} GB and {MAX_HOURS} hours.",
        ).strip()
    use_queue = source == "YouTube" and _config_value("SLIDENOTES_QUEUE", "0") == "1"
    if source == "YouTube":
        browser_url = _browser_capture_url(youtube_url)
        bc_left, bc_right = st.columns([2.2, 1], vertical_alignment="center")
        bc_left.caption("No 403 & no laptop needed: capture crisp slides directly in Chrome or Edge using your own browser tab.")
        bc_right.link_button("Open Browser Capture", browser_url, icon=":material/open_in_new:", width="stretch")
    if use_queue:
        st.caption("Owner worker queue is enabled. If the worker is offline, YouTube links automatically fall back to a 320×180 storyboard draft.")
    deduplicate = st.radio(
        "Capture mode", ["Unique slides", "Every step"], horizontal=True, key="modes",
        help="Unique slides creates one PDF and one PowerPoint. Every step also samples continuous motion every 10 seconds and splits files every 100 captures.",
    ) == "Unique slides"
    out_cols = st.columns(2 if source == "YouTube" else 1)
    export_docx = out_cols[0].checkbox(
        "Include Word file (.docx) with slide text",
        value=True,
        help="Extracts text from every unique slide using parallel OCR into one editable Word document.",
    )
    include_video = False
    if source == "YouTube":
        include_video = out_cols[1].checkbox(
            "Also download video (MP4)",
            value=False,
            help="Downloads 720p H.264 MP4 with audio directly in Streamlit (no 128 MB cap unless optional Render queue is enabled). Uses full download instead of storyboard shortcut.",
        )

    with st.expander("Capture settings", icon=":material/tune:"):
        fast_storyboard = False
        if source == "YouTube":
            fast_storyboard = st.checkbox(
                "Fast mode (storyboard → 720p capture)",
                value=True,
                help="Scans YouTube storyboard thumbnails first, then grabs only unique slides at 720p. Falls back automatically to full download if needed.",
            )
        col_interval, col_sensitivity = st.columns(2)
        with col_interval:
            frame_interval = st.select_slider(
                "Preferred sampling interval",
                options=[0.5, 1.0, 2.0],
                value=0.5,
                format_func=lambda seconds: (
                    f"{seconds:g} second" if seconds == 1 else f"{seconds:g} seconds"
                ),
                help="0.5-second sampling gives the closest match to the selected pre-transition capture time, at the cost of more processing.",
            )
        with col_sensitivity:
            sensitivity = st.slider(
                "Slide detection sensitivity",
                min_value=1,
                max_value=5,
                value=5,
                help="Level 4-5 is highly sensitive to single line additions, progressive bullets, and subtle text edits.",
            )
        pre_change_seconds = st.select_slider(
            "Capture slide before transition",
            options=[0.5, 1.0, 2.0],
            value=0.5,
            format_func=lambda seconds: (
                f"{seconds:g} second before" if seconds == 1 else f"{seconds:g} seconds before"
            ),
            help="Selects the closest stable sampled frame before the detected change. Use 0.5-second sampling for the closest match to a 0.5-second offset.",
        )
        st.caption("Long recordings automatically use wider sampling intervals, up to 3 seconds. Shorter sections preserve fast changes.")
        st.markdown("**Time range**")
        st.caption("For longer courses, export one section at a time. YouTube downloads still need to fit the full file limit.")
        left, right = st.columns(2)
        start_minutes = left.number_input("Start minute", min_value=0, value=0)
        end_minutes = right.number_input("End minute (0 for end of video)", min_value=0, value=0)

        st.markdown("**Presenter and slide cleanup**")
        opt_col1, opt_col2 = st.columns(2)
        with opt_col1:
            ignore_presenter = st.checkbox(
                "Ignore presenter face / webcam motion",
                value=True,
                help="Masks and ignores moving presenter face/webcam so only slide text and image changes trigger transitions.",
            )
            presenter_location = st.selectbox(
                "Presenter location",
                options=[
                    "Auto-detect (Face + Motion)",
                    "Bottom-Right",
                    "Top-Right",
                    "Bottom-Left",
                    "Top-Left",
                    "None (No presenter on video)",
                ],
                index=0,
                help="Where the presenter webcam overlay is located. Auto-detect finds it automatically.",
            )
            filter_faces = st.checkbox(
                "Filter full-screen speaker shots",
                value=True,
                help="Skips frames that show only the presenter full-screen with no slides.",
            )
        with opt_col2:
            trim_borders = st.checkbox(
                "Trim black letterbox borders",
                value=source == "Upload MP4",
                help="Cropping can change the image dimensions. Leave this off to keep the full YouTube frame.",
            )
            enable_perspective = st.checkbox(
                "Perspective correction (for filmed projector screens)",
                value=False,
                help="Enable only if the video is filmed with a physical camera pointing at a projector screen.",
            )
            extract_ocr = st.checkbox(
                "Extract searchable slide text (OCR)",
                value=False,
                help="Adds recognized slide text to the results. OCR can take extra time.",
            )

    current_job = st.session_state["video_job"]
    job_running = current_job is not None and current_job["status"] == "running"
    process_video = st.button(
        "Extract slides", type="primary", icon=":material/auto_awesome:",
        disabled=job_running, width="stretch",
    )
    if process_video and not youtube_url:
        st.warning("Choose an MP4 to get started." if source == "Upload MP4" else "Paste a YouTube link to get started.")
        return

    exports_match_url = (
        bool(youtube_url)
        and not process_video
        and st.session_state["processed_url"] == youtube_url
        and current_job is not None and current_job["status"] == "complete"
    )
    if exports_match_url:
        parts = current_job["result"]["parts"]
        if len(parts) > 1:
            choice = st.selectbox(
                "Download a part", range(len(parts)), key=f"part-{current_job['id']}",
                format_func=lambda i: f"Part {i+1} of {len(parts)} · Slides {parts[i][0]}–{parts[i][1]}",
            )
        else:
            choice = 0
        pdf_column, ppt_column = st.columns(2)
        _, _, ppt, pdf = parts[choice]
        for column, label, path, mime in (
            (ppt_column, "Download PowerPoint", ppt, "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
            (pdf_column, "Download PDF", pdf, "application/pdf"),
        ):
            with path.open("rb") as stream:
                column.download_button(label, stream, file_name=path.name, mime=mime,
                                       width="stretch", on_click="ignore")
        extra_downloads = []
        docx_path = current_job["result"].get("docx")
        video_file = current_job["result"].get("video")
        if docx_path and docx_path.is_file():
            extra_downloads.append((
                "Download Word (.docx)", docx_path, "slides.docx",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ))
        if video_file and video_file.is_file():
            ext = video_file.suffix.lstrip(".").upper()
            mime = "video/mp4" if video_file.suffix.lower() == ".mp4" else "video/webm"
            extra_downloads.append((f"Download Video ({ext})", video_file, video_file.name, mime))
        if extra_downloads:
            extra_cols = st.columns(len(extra_downloads))
            for col, (label, path, fname, mime) in zip(extra_cols, extra_downloads):
                with path.open("rb") as stream:
                    col.download_button(label, stream, file_name=fname, mime=mime,
                                        width="stretch", on_click="ignore")
        if video_file and video_file.is_file() and video_file.stat().st_size > 150 * 1024**2:
            st.caption(f"Large video ({video_file.stat().st_size / 1024**2:.0f} MB): browser downloads may take longer on hosted Streamlit.")

    if current_job and not job_running and st.button("Clear results"):
        if current_job.get("result"):
            current_job["result"]["exports"].cleanup()
        for key in ("processed_url", "slide_texts", "video_job"):
            st.session_state[key] = None
        st.rerun()

    if process_video and youtube_url:
        if end_minutes and (end_minutes <= start_minutes or end_minutes - start_minutes > MAX_HOURS * 60):
            st.error(f"Choose a positive time range of at most {MAX_HOURS * 60} minutes.")
            return
        try:
            if upload is None:
                _validate_youtube_url(youtube_url)
        except ValueError as error:
            st.error(str(error))
            return
        st.session_state["slide_texts"] = None
        if current_job and current_job.get("result"):
            current_job["result"]["exports"].cleanup()
        st.session_state["processed_url"] = None
        job = {
            "id": hashlib.sha256(f"{youtube_url}|{time.time()}".encode()).hexdigest()[:12],
            "status": "running",
            "stage": "starting",
            "progress": None,
            "message": "",
            "cancel_event": threading.Event(),
            "lock": threading.Lock(),
            "result": None,
            "timings": {},
        }
        options = {
            "upload": upload,
            "frame_interval": frame_interval,
            "sensitivity": sensitivity,
            "pre_change_seconds": pre_change_seconds,
            "ignore_presenter": ignore_presenter,
            "presenter_location": presenter_location,
            "filter_faces": filter_faces,
            "deduplicate": deduplicate,
            "trim_borders": trim_borders,
            "enable_perspective": enable_perspective,
            "extract_ocr": extract_ocr,
            "fast_storyboard": fast_storyboard,
            "export_docx": export_docx,
            "include_video": include_video,
            "gemini_key": "" if use_queue else _config_value("GEMINI_API_KEY", ""),
            "gemini_model": "" if use_queue else _config_value("GEMINI_OCR_MODEL", "gemini-2.0-flash"),
            "start_seconds": start_minutes * 60,
            "end_seconds": end_minutes * 60,
        }
        worker = threading.Thread(
            target=remote_job if use_queue else _process_video_job,
            args=(youtube_url.strip(), options, job),
            daemon=True,
        )
        job["thread"] = worker
        st.session_state["video_job"] = job
        worker.start()
        st.rerun()

    @st.fragment(run_every=1 if job_running else None)
    def render_video_job():
        job = st.session_state.video_job
        with job["lock"]:
            status, message, result, timings = (job[k] for k in ("status","message","result","timings"))
            stage, progress = job["stage"], job["progress"]
        if job_running and status != "running":
            st.rerun(scope="app")
        if status == "running":
            st.progress(float(progress or 0), text=stage.capitalize())


            if message:
                st.caption(message)
            if st.button("Cancel processing", key=f"cancel-{job['id']}"):
                job["cancel_event"].set()
                st.warning("Cancelling safely; the current stage may take a moment to stop.")
        elif status == "downloads":
            show_downloads(job)
        elif status == "complete":
            if result and st.session_state["processed_url"] != result["url"]:
                st.session_state["processed_url"] = result["url"]
                st.session_state["slide_texts"] = result["slide_texts"]
                st.rerun(scope="app")
            st.success(message)
            if result and result.get("is_fallback") and result.get("browser_url"):
                st.info("Want sharp 720p slides? Continue directly in Browser Capture with this video pre-filled.")
                st.link_button(
                    "Continue in Browser Capture (720p, no 403)",
                    result["browser_url"],
                    type="primary",
                    icon=":material/open_in_new:",
                    width="stretch",
                )
                _trigger_browser_redirect(result["browser_url"], job["id"])

            st.caption(
                "Stage times: "
                + " · ".join(
                    f"{name}: {seconds:.1f}s"
                    for name, seconds in timings.items()
                )
            )
        elif status == "cancelled":
            st.warning(message)
        elif status == "error":
            st.error(message)
            fallback_url = job.get("fallback_url")
            if fallback_url:
                st.link_button(
                    "Continue in Browser Capture (720p, no 403)",
                    fallback_url,
                    type="primary",
                    icon=":material/open_in_new:",
                    width="stretch",
                )
                _trigger_browser_redirect(fallback_url, job["id"])
    if job_running or current_job is not None:
        render_video_job()

    if exports_match_url:
        total_slides = len(st.session_state["slide_texts"])
        st.subheader(f"Review captures ({total_slides})")
        slides = st.session_state["slide_texts"]
        if any(row[2] for row in slides):
            transcript = "\n\n".join(format_timestamp(t) + "\n" + body for t, _, body in slides)
            st.download_button("Download OCR notes", transcript, file_name="notes.txt")
            query = st.text_input("Search slide text")
        else:
            query = ""
        matches = [(i, row) for i, row in enumerate(slides, 1) if query.casefold() in row[2].casefold()]
        if not matches:
            st.info("No slides match your search.")
            return
        page = st.selectbox("Preview page", range(1, math.ceil(len(matches)/6)+1))
        for idx, (timestamp, image_bytes, text) in matches[(page-1)*6:page*6]:
            if not youtube_url.startswith("upload:"):
                st.link_button("Watch from " + format_timestamp(timestamp), _validate_youtube_url(youtube_url) + f"&t={int(timestamp)}s")
            ts_str = format_timestamp(timestamp)
            st.markdown(f"**Slide {idx}** (Timestamp: `{ts_str}`)")
            st.image(image_bytes.read_bytes(), width="stretch")
            if text:
                with st.expander("Extracted Slide Text"):
                    st.text(text)
            st.write("---")


if __name__ == "__main__":
    main()


