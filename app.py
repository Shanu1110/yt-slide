import io, hashlib, logging, math, os, shutil, subprocess, tempfile, threading, time
from pathlib import Path
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse
import cv2
import numpy as np
import pytesseract
import streamlit as st
import yt_dlp as youtube_dl
from PIL import Image
from pptx import Presentation
from pptx.util import Inches
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas


logger = logging.getLogger(__name__)

import re
from urllib.parse import parse_qs
from limits import JOB_SEMAPHORE
from remote_jobs import remote_job, show_downloads
from instagram_post import render_instagram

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

def download_video(url, progress_callback, cancel_event, directory):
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
    opts = {
        "format": "bestvideo[height=720][ext~='^(mp4|webm)$']/best[ext=mp4][height=720]",
        "outtmpl": str(target), "noplaylist": True, "quiet": True,
        "max_filesize": byte_limit, "retries": 2,
        "progress_hooks": [progress], "cachedir": False,
        "js_runtimes": {"node": {}, "deno": {}},
        "check_formats": "selected",
        "noprogress": True,
        "skip_unavailable_fragments": False,
        "fragment_retries": 1,
        "socket_timeout": 20,
    }
    with youtube_dl.YoutubeDL(opts) as downloader:
        info = downloader.extract_info(_validate_youtube_url(url), download=False, process=False)
        duration = info.get("duration")
        if info.get("is_live") or not duration or not math.isfinite(duration) or duration <= 0 or duration > 86400:
            raise ValueError("Choose a completed recording with a known duration.")
        _check_cancelled(cancel_event)
        downloader.process_ie_result(info, download=True)
        target = next((Path(directory) / name for name in ("source.mp4", "source.webm")
                       if (Path(directory) / name).is_file()), target)
    if not target.exists() or target.stat().st_size > byte_limit:
        raise ValueError("No recording within the download limit was available.")
    return str(target), duration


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
        "-protocol_whitelist", "file", "-f", "matroska" if str(video_path).endswith(".webm") else "mov", "-threads", str(FRAME_WORKERS),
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


def export_parts(entries, folder, ocr, job, single=False):
    """Export contiguous groups and keep only one group of JPEGs in RAM."""
    parts, previews = [], []
    count = len(entries)
    size = max(1, count) if single else SLIDES_PER_PART
    for offset in range(0, count, size):
        number = len(parts) + 1
        rows = []
        for timestamp, source in entries[offset:offset + size]:
            _check_cancelled(job["cancel_event"])
            image = folder / f"slide-{len(previews)+1:05d}.jpg"
            if isinstance(source, bytes):
                image.write_bytes(source)
            else:
                shutil.copyfile(source, image)
            notes = ""
            if ocr:
                with Image.open(image) as slide:
                    notes = pytesseract.image_to_string(slide).strip()
            previews.append((timestamp, image, notes))
            rows.append((timestamp, image.read_bytes(), notes))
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
                set_stage("downloading native 720p video")
                video_path, duration = download_video(
                    url, download_progress, job["cancel_event"], temp_dir
                )

            source_size = ""
            if not url.startswith("upload:"):
                probe = subprocess.run([
                    shutil.which("ffprobe") or str(Path(FFMPEG_PATH).with_name("ffprobe.exe")),
                    "-v", "error", "-protocol_whitelist", "file",
                    "-f", "matroska" if video_path.endswith(".webm") else "mov",
                    "-select_streams", "v:0", "-show_entries", "stream=width,height",
                    "-of", "csv=p=0", video_path
                ], capture_output=True, timeout=20, check=True)
                width, height = map(int, probe.stdout.strip().split(b",")[:2])
                if height != 720:
                    raise ValueError("A native 720p source is required.")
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
                      and not options["enable_perspective"] and options["deduplicate"])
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

            presenter_mask = None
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

            set_stage("building PowerPoint and PDF" + (" with OCR" if options["extract_ocr"] else ""))
            exports = tempfile.TemporaryDirectory(prefix="slidenotes-exports-")
            slide_texts, parts = export_parts(
                unique_slides.entries, Path(exports.name), options["extract_ocr"], job,
                single=options["deduplicate"]
            )
            _check_cancelled(job["cancel_event"])
            timings[stage] = timings.get(stage, 0) + time.monotonic() - stage_started
            stage = None
            _update_job(
                job,
                status="complete",
                progress=1.0,
                message=f"{source_size}{len(slide_texts)} slides exported · sampled every {interval:g}s.",
                result={
                    "url": url,
                    "slide_texts": slide_texts,
                    "parts": parts,
                    "exports": exports,
                    "timings": timings,
                    "duration": duration,
                },
            )
            exports = None  # Session now owns the temporary files.
    except ProcessingCancelled:
        _update_job(job, status="cancelled", message="Processing cancelled.")
    except (youtube_dl.utils.DownloadError, youtube_dl.utils.ExtractorError) as error:
        reason = str(error).lower()
        if "bot" in reason or "sign in" in reason:
            detail = "YouTube requires sign-in from this server."
        elif "403" in reason:
            detail = "YouTube denied access to the video stream (403)."
        elif "format" in reason:
            detail = "YouTube did not provide a playable 720p stream to this server."
        elif "429" in reason:
            detail = "YouTube is limiting requests. Please try again later."
        else:
            detail = "YouTube could not deliver this video to the server."
        _update_job(job, status="error", message=detail + " No low-resolution previews were substituted.")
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


def main():
    st.session_state.setdefault("processed_url", None)
    st.session_state.setdefault("slide_texts", None)
    st.session_state.setdefault("video_job", None)

    import interface
    st.set_page_config(page_title="SlideNotes", page_icon=":material/layers:", layout="wide")
    st.html(Path(__file__).with_name("style.css"))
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
    use_queue = source == "YouTube" and os.environ.get("SLIDENOTES_QUEUE", "1" if os.name != "nt" else "0") == "1"
    if use_queue:
        st.caption("The owner's computer processes public links one at a time. Keep this tab open. Downloads expire in 1 hour.")
    deduplicate = st.radio(
        "Capture mode", ["Unique slides", "Every step"], horizontal=True, key="modes",
        help="Unique slides creates one PDF and one PowerPoint. Every step also samples continuous motion every 10 seconds and splits files every 100 captures.",
    ) == "Unique slides"

    with st.expander("Capture settings", icon=":material/tune:"):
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


