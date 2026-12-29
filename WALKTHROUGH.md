# SlideNotes — Architecture & Technical Walkthrough

A complete guide to how **SlideNotes** works end to end across Streamlit Cloud, Render, GitHub Pages, and the optional Windows background worker.

## Live Endpoints

| Component | URL | Purpose |
| --- | --- | --- |
| **Web App (UI)** | https://shanu-slidenotes.streamlit.app/ | Main user interface (YouTube, Instagram, Upload MP4) |
| **Browser Capture** | https://shanu1110.github.io/yt-slide/ | Client-side tab/file capture (no 403, no laptop needed) |
| **Render Relay Health** | https://shanu-slidenotes.onrender.com/health | Reports whether the 720p owner worker is online |

---

## 1. High-Level Architecture

YouTube actively blocks datacenter IPs (Streamlit Cloud, Render, Vercel, AWS, GitHub Actions) with HTTP `403` / bot checks on `googlevideo.com` video streams, while residential IPs work normally. SlideNotes solves this with a layered hybrid design:

```mermaid
flowchart TD
    User["User Browser"] --> ST["Streamlit Cloud (app.py)"]
    ST -->|"Instagram / Upload MP4"| LocalPipe["Direct Streamlit Pipeline"]
    ST -->|"YouTube (SLIDENOTES_QUEUE=1)"| Health{"Render /health online?"}
    Health -->|"Yes"| Relay["Render Relay (relay.py)"]
    Relay <-->|"HTTPS long-poll (outbound only)"| Worker["Windows Worker (owner_worker.py)"]
    Worker -->|"Fast Pass 1: i.ytimg.com"| SB["Storyboard Sheets"]
    Worker -->|"Fast Pass 2: sparse seeks"| YT["YouTube 720p Stream"]
    Worker -->|"Fallback / MP4 download"| YT
    Worker -->|"PUT artifacts (<=128 MB)"| Relay
    Worker -.->|"Optional >128 MB video"| R2["Cloudflare R2 (presigned URL)"]
    Relay -->|"Download links (1h TTL)"| User
    Health -->|"No (PC off/sleeping)"| Draft["320x180 Storyboard Draft (in Streamlit)"]
    Draft -->|"Seamless handoff (?video=ID)"| Pages["GitHub Pages (docs/index.html)"]
    LocalPipe -->|"PDF / PPTX / DOCX"| User
    Draft -->|"Draft PDF / PPTX / DOCX"| User
    Pages -->|"Client-side PDF / PPTX"| User
```

**Why this design works well:**
- **When your PC is on:** Full **720p slides + parallel OCR + Word `.docx` + PDF + PowerPoint + optional H.264 MP4**, triggered automatically from the public Streamlit link.
- **When your PC is off:** Visitors still get an **~8-second 320×180 Storyboard Draft** immediately plus a seamless handoff to **[Browser Capture](https://shanu1110.github.io/yt-slide/)** (which runs on the visitor's own browser & IP, avoiding `403`).
- **Always on with zero PC needed:** **Instagram** and **Upload MP4** run 100% inside Streamlit Cloud.

---

## 2. Repository Layout

```text
yt-slide/
├── app.py                   # Streamlit Cloud entry point, capture/OCR/export pipeline
├── Dockerfile               # Minimal relay container image (Python 3.13 slim)
├── .dockerignore            # Allowlist of files copied into Render Docker build
├── requirements.txt         # Python dependencies (Streamlit, OpenCV, python-docx, etc.)
├── packages.txt             # System packages on Streamlit Cloud (ffmpeg, tesseract)
├── package.json             # JS deps used to bundle docs/pdf.js and docs/ppt.js
├── .streamlit/config.toml   # Theme & 300 MB upload limit
├── slidenotes/              # Core Python package
│   ├── __init__.py
│   ├── interface.py         # Shared masthead, source tabs, SVG artwork, footer
│   ├── instagram_post.py    # Public Instagram embed parser & exporter
│   ├── limits.py            # Process-wide BoundedSemaphore(1) concurrency guard
│   ├── job_settings.py      # Render relay URL (BASE) & strict payload validation
│   ├── remote_jobs.py       # Relay queue client, offline worker fallback, download UI
│   ├── owner_worker.py      # Outbound HTTPS worker claiming jobs from Render
│   ├── relay.py             # Starlette single-instance temporary job queue (Render)
│   └── r2_storage.py        # Optional Cloudflare R2 upload & URL validator
├── assets/                  # UI styling and inline SVGs
│   ├── style.css
│   ├── logo.svg
│   └── notes.svg
├── docs/                    # GitHub Pages client-side Browser Capture app
│   ├── index.html
│   ├── capture.js
│   ├── pdf.js / ppt.js
│   └── PDF-LICENSE.txt / PPT-LICENSE.txt
├── scripts/                 # Windows worker helper scripts
│   ├── manage-worker.ps1    # start / stop / status
│   └── setup-autostart.ps1  # install / uninstall / status login shortcut
└── tests/                   # Unit & Streamlit AppTest suite
    ├── test_app.py
    ├── test_instagram.py
    └── test_relay.py
```

Ignored local runtime files (never committed):
- `.worker/` — private worker auth `token`, `worker.pid`, `worker.log`, `errors.log`, `output.log`.
- `.venv/` — local Python virtual environment.
- `node_modules/` — JS build dependencies for `docs/`.

---

## 3. End-to-End Processing Flows

### A. YouTube — Fast Two-Pass Storyboard Extraction (default for Unique slides)

Implemented in [app.py](app.py):

1. **Pass 1 — Storyboard Scan (`_fetch_storyboard_slides` / `extract_storyboard_candidates`)**
   - Uses `yt-dlp` (`extract_info(..., download=False)`) with `_ytdlp_js_runtimes()` (finds system `node` or bundled `nodejs_wheel` binary).
   - Selects the sharpest storyboard sprite sheet format (`width × height`, e.g. `320×180`, `3×3` grid) and a direct video stream (`720p` H.264 MP4 preferred, with fallback to `360p–1080p`).
   - Downloads only sprite sheets overlapping `[start_seconds, end_seconds]` (capped at 25 MB total).
   - Slices each sheet into `(timestamp, frame)` tiles (`slice_storyboard_sheet`), optionally builds a presenter mask, runs `detect_slide_changes()` + `completed_slides()`, and returns only candidate unique slide timestamps.
2. **Pass 2 — Sparse 720p Frame Capture (`grab_remote_frames`)**
   - Runs parallel FFmpeg seeks (`-ss <ts> -i <stream_url> -frames:v 1 -q:v 2`) capped at 3 workers when `HOSTED=1` or 4 workers locally.
   - Applies optional face filtering, border trimming, and perspective correction.
   - Runs `completed_slides()` again on the real 720p captures to drop near-duplicates.
   - If seeking fails/times out on > 20% of frames, automatically falls back to the full download path (`download_video` + `scan_native`).

Typical benchmark (verified live on a 720p math tutorial):
- Short 2-min clip: **~16s total** (storyboard 9.5s + 720p grabs 6.0s + OCR 0.8s + DOCX 0.04s).
- Full lecture (14 unique slides): **~50s total** (storyboard 23.4s + 19 grabs 21.4s + OCR 5.5s + DOCX 0.09s).

### B. YouTube — Full Download Path (`Every step`, `Also download video`, or fallback)

- `download_video()` downloads with `concurrent_fragment_downloads: 4` and H.264-preferred format selection (`_video_download_format`):
  - **With audio (`include_video=True`):** Prefers `avc1` 720p MP4 + M4A audio (`merge_output_format: "mp4"`), falling back cleanly through MP4/WebM/≤1080p.
  - **Video-only (`include_video=False`):** Prefers 720p MP4/WebM with safe fallbacks down to 360p / up to 1080p (displays actual resolution in completion banner).
- `scan_native()` pipes full-size MPJPEG frames from FFmpeg (keeping up to 256 MB compressed JPEGs in RAM and spilling excess to temp disk), or `extract_frames()` when trimming/perspective correction is enabled.
- `plan_scan()` dynamically widens sampling interval (`0.5s` → up to `3s`) on long recordings to respect storage limits (6 hours / 2 GB when `HOSTED=1`).

### C. Slide Detection & Completion Filtering

1. **Full-screen face filter (`is_full_screen_face`)**: Uses thread-local OpenCV Haar cascade classifiers to skip speaker-only shots.
2. **Presenter / webcam mask (`build_presenter_mask`)**: Supports manual corners (`Top/Bottom-Left/Right`) or `Auto-detect` combining repeated face detections and sustained corner motion frequency.
3. **Slide change detection (`detect_slide_changes`)**: Compares 640×360 grayscale frames (with presenter mask zeroed out), combining mean absolute difference + fraction of pixels changing by > 18. Captures stable runs before transitions and checkpoints continuous motion every 10 seconds. Rejects near-black transition frames.
4. **Completed slides (`completed_slides`)**: Builds high-frequency ink masks (subtracting recurring static borders/branding shared across frames) and keeps the final completed version before significant ink replacement (> 50% loss and > 18% gain). Deduplicates revisits using packed-bit Hamming overlap (> 93%).

### D. Parallel OCR & File Exports

- **Parallel OCR (`extract_ocr_parallel`)**:
  - Runs whenever **Extract searchable slide text (OCR)** or **Include Word file (`.docx`)** is enabled.
  - **Default engine:** Local Tesseract (`pytesseract`) across a thread pool (`2` workers on `HOSTED=1` to fit ~1 GB RAM containers, `6` locally; override with `SLIDENOTES_OCR_WORKERS`).
  - **Optional Gemini Vision OCR:** When `GEMINI_API_KEY` is configured (env var or Streamlit Secrets), calls Gemini REST API (`gemini-2.0-flash` by default) for superior math symbol (`Δ`, `∠`, `√`) and handwriting transcription, falling back per slide to Tesseract on any error.
- **Exports:**
  - **PowerPoint (`.pptx`)** (`create_ppt`): Widescreen 16:9 deck with centered aspect-preserving slide images, timestamps + OCR text in speaker notes.
  - **PDF (`.pdf`)** (`create_pdf`): 960×564 pages with centered images, visible timestamp footer, and optional invisible searchable OCR text layer (`textRenderMode = 3`).
  - **Word (`.docx`)** (`create_docx`): Single combined editable document with heading (`Slide N — MM:SS`), clickable YouTube timestamp hyperlink (`&t=Xs`), cleaned OCR text paragraphs, and a clear placeholder for image-only slides.
  - **Video (`.mp4` / `.webm`)**: Optional H.264 720p MP4 with audio. No size cap in local/direct Streamlit mode (browser download note > 150 MB); on the optional Render relay, ≤ 128 MB transfers through Render and > 128 MB can offload to Cloudflare R2.
- **Part splitting (`export_parts`)**: `Unique slides` exports a single PDF/PPTX pair; `Every step` splits into numbered pairs of up to 100 slides each. `slides.docx` always contains all unique slides in one file.

### E. Offline Worker / 403 Fallback & Seamless Browser Capture Handoff

1. When `SLIDENOTES_QUEUE=1`, `remote_job()` checks `BASE/health` immediately (8s timeout). If the worker is offline or Render is unreachable/sleeping, it skips the 120s wait and runs `storyboard_draft_only=True` directly in Streamlit.
2. When `SLIDENOTES_QUEUE=0` and YouTube returns `403` / bot check / `only images` / `format`, `_process_video_job()` automatically invokes `extract_storyboard_draft()`, which reads only `i.ytimg.com` storyboards (never touching `googlevideo.com`).
3. Whenever fallback occurs:
   - On **storyboard draft fallback**, draft downloads remain available on screen, accompanied by a primary **Continue in Browser Capture (720p, no 403)** button (`?video=<id>` pre-filled) and a one-time `window.open(..., '_blank', 'noopener')` attempt.
   - On **hard YouTube errors**, shows the error, primary link button, and triggers the same one-time handoff.

### F. Browser Capture (`docs/index.html` + `docs/capture.js`)

Runs 100% client-side in desktop Chrome or Edge:
- Reads `?video=<id>` query parameter to pre-fill the YouTube URL.
- Uses `navigator.mediaDevices.getDisplayMedia` (tab-only, no audio) or local MP4/WebM file seeking.
- Samples every 500 ms at up to 1280×720, detects changes on a 320×180 canvas, and exports 100-slide parts directly in the browser using bundled `pdf.js` (jsPDF) and `ppt.js` (PptxGenJS).
- Never touches Render, Streamlit, or the owner's PC, so it never encounters datacenter `403`.

### G. Instagram Photo Embeds (`instagram_post.py`)

- Validates HTTPS `instagram.com/p/<code>/` links (up to 10 posts, 100 MB batch, 20 photos / 60 MB per post).
- Parses public `/embed/captioned/` HTML (`contextJSON` GraphQL payload or single `EmbeddedMediaImage`), skipping video items and validating CDN hosts (`.cdninstagram.com` / `.fbcdn.net`).
- Preserves original JPEG/PNG bytes when EXIF orientation allows; converts WebP and rotated photos losslessly to PNG.
- Exports one PDF (each page matches photo aspect ratio) and one PowerPoint (median aspect ratio deck, zero cropping).

---

## 4. Hosted Queue, Relay & Worker Security

### Relay API (`relay.py`, deployed on Render via `Dockerfile`)

| Endpoint | Method | Auth | Purpose |
| --- | --- | --- | --- |
| `/` | `GET` | Public | Redirects to Streamlit app (forwards `?video=<id>`) |
| `/health` | `GET` | Public | Returns `{"online": bool, "version": 1}` (`online` if worker seen within 110s) |
| `/jobs` | `POST` | Public | Validates payload (`job_settings.validated`), enforces limits (4 active, 8/hr) |
| `/jobs/{key}` | `GET` / `DELETE` | Key possession | Returns status/progress/files/`video_url`, or marks job cancelled |
| `/files/{key}/{name}` | `GET` | Key possession | Streams `SlideNotes-{name}` (`private, no-store`) |
| `/work` | `POST` | Worker token | 25s long-poll claiming the next queued job |
| `/work/{key}` | `POST` | Worker token | Updates progress/state/message and optional validated R2 `video_url` |
| `/work/{key}/{name}` | `PUT` | Worker token | Uploads `part-NNN.(pdf|pptx)`, `slides.docx`, or `video.(mp4|webm)` (≤ 128 MB) |

### Security Controls
- **Worker auth:** Constant-time `hmac.compare_digest(sha256(token), TOKEN_HASH)`. Secret lives only in ignored `.worker/token`.
- **Payload validation:** `job_settings.validated()` strictly type-checks all fields and strips unknown keys (so secrets like `GEMINI_API_KEY` are never sent to Render).
- **Filename allowlist:** Only `part-NNN.(pdf|pptx)`, `slides.docx`, and `video.(mp4|webm)` accepted on upload (atomic `.partial-*` write + `os.replace`).
- **R2 URL validation:** `r2_storage.is_valid_video_url()` permits only HTTPS URLs on `*.r2.cloudflarestorage.com`.
- **Ephemeral retention:** Jobs and files auto-prune after 1 hour or on relay restart; running jobs time out after 300s without worker heartbeat.
- **No-cookie processing:** Neither YouTube nor Instagram uses personal account cookies.
- **Non-root container:** `Dockerfile` runs as `USER 10001`.
- **Recent export cache:** `owner_worker.py` caches the single most recent small single-part export (`≤ 32 MB`, excluding video) for 15 minutes keyed by validated options.

---

## 5. Configuration Reference

Configure via environment variables or **Streamlit Cloud → Settings → Secrets** (`_config_value()` reads env vars first, then `st.secrets` on the main UI thread):

| Variable | Default | Where | Purpose |
| --- | --- | --- | --- |
| `SLIDENOTES_QUEUE` | `"0"` | Streamlit | `"1"` routes YouTube jobs through Render + Windows worker |
| `SLIDENOTES_BROWSER_URL` | `https://shanu1110.github.io/yt-slide/` | Streamlit | Base URL for Browser Capture handoff |
| `HOSTED` | `"1"` | Streamlit / Worker | Enforces safe hosted limits (6h max, 2 GB cap, 2 OCR workers) |
| `SLIDENOTES_OCR_WORKERS` | `2` hosted / `6` local | Streamlit / Worker | Override parallel Tesseract worker count |
| `GEMINI_API_KEY` | unset | Streamlit / Worker | Optional Gemini Vision OCR for math & handwriting |
| `GEMINI_OCR_MODEL` | `gemini-2.0-flash` | Streamlit / Worker | Gemini model name for Vision OCR |
| `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET` | unset | Worker | Optional Cloudflare R2 offload for videos > 128 MB (requires `boto3`) |

---

## 6. Operations & Maintenance

### Windows Worker (Hands-Free)
```powershell
.\scripts\manage-worker.ps1 status
.\scripts\manage-worker.ps1 start
.\scripts\manage-worker.ps1 stop

# Auto-start silently on Windows login (Startup folder shortcut)
.\scripts\setup-autostart.ps1 install
.\scripts\setup-autostart.ps1 uninstall
```

### Local Development & Tests
```sh
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m streamlit run app.py
```

### Deployment Checklist
- **Streamlit Cloud:** Auto-deploys from `main` using `app.py`, `requirements.txt`, `packages.txt`, and `.streamlit/config.toml`. Set `SLIDENOTES_QUEUE = "1"` in Secrets to use the Windows worker.
- **Render (optional relay):** Auto-deploys from `main` using `Dockerfile` and `.dockerignore` (whitelists `slidenotes/__init__.py`, `slidenotes/relay.py`, `slidenotes/job_settings.py`, and `slidenotes/r2_storage.py`).
- **GitHub Pages:** Enable **Settings → Pages → Deploy from a branch (`main` / `/docs`)**.

---

## 7. Known Limitations & Trade-Offs

- **Datacenter IP blocking:** No free cloud host avoids YouTube `403` on `googlevideo.com`. Full 720p + MP4 requires either your PC worker (`owner_worker.py`), a paid residential proxy, **Upload MP4**, or **Browser Capture**.
- **Storyboard draft quality:** `320×180` tiles are great for fast slide outlines but too blurry for dense math/code OCR.
- **Tesseract math symbols:** Local Tesseract can misread symbols like `Δ` or `∠`; configure `GEMINI_API_KEY` for higher accuracy on math/handwritten lectures.
- **Render free tier:** 512 MB RAM and 15-min idle spin-down make it ideal for the tiny `relay.py` (~30 MB RAM), not for hosting the full OpenCV/FFmpeg/Tesseract Streamlit UI.
