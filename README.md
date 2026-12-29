# SlideNotes

**Turn public YouTube tutorials, Instagram photo posts, and MP4 recordings into study notes (PDF, PowerPoint, and editable Word `.docx`).**

### Quick Links

- **Live App (Streamlit):** [shanu-slidenotes.streamlit.app](https://shanu-slidenotes.streamlit.app/)
- **Browser Capture (GitHub Pages — no 403, no laptop needed):** [shanu1110.github.io/yt-slide](https://shanu1110.github.io/yt-slide/)
- **Relay Health:** [shanu-slidenotes.onrender.com/health](https://shanu-slidenotes.onrender.com/health)
- **Full Technical Walkthrough:** [WALKTHROUGH.md](WALKTHROUGH.md)

Slide images are screenshots, not editable shapes. OCR text is exported into `slides.docx` (and optional searchable PDF layer / PowerPoint notes).

---

## How it works

1. **YouTube tutorials**
   - **When your PC worker is online (`SLIDENOTES_QUEUE=1`):** Two-pass fast extraction scans YouTube storyboard sprite sheets first, then captures only unique slide timestamps at 720p via FFmpeg, runs parallel OCR, and returns **PDF**, **PowerPoint**, **Word (`.docx`)**, and optional **H.264 MP4** with audio.
   - **When the worker is offline or YouTube blocks cloud IPs (`403`):** Automatically falls back to a fast **320×180 storyboard draft** and offers/opens the pre-filled **[Browser Capture](https://shanu1110.github.io/yt-slide/)** page (`?video=<id>`) so users seamlessly capture crisp slides in Chrome or Edge using their own browser.
2. **Instagram photo posts**
   - Reads public `instagram.com/p/` embeds directly in Streamlit, preserves photo order (skipping videos), and exports one PDF and one PowerPoint.
   - Supports up to 10 posts and 100 MB per batch (20 photos and 60 MB per post).
3. **Upload MP4**
   - Processes uploaded MP4 files (up to 300 MB) directly inside Streamlit with zero external worker needed.

---

## Project structure

```text
yt-slide/
├── app.py                   # Streamlit Cloud entry point & pipeline
├── Dockerfile               # Render relay container image
├── .dockerignore            # Docker allowlist for Render build
├── requirements.txt         # Python dependencies
├── packages.txt             # System packages (ffmpeg, tesseract)
├── package.json             # JS deps used to bundle docs/pdf.js & ppt.js
├── README.md                # Quick links & overview
├── WALKTHROUGH.md           # Full architecture & technical walkthrough
├── .streamlit/config.toml   # Streamlit theme & upload limits
├── slidenotes/              # Core Python package
│   ├── __init__.py
│   ├── interface.py         # Shared header, source tabs, and footer
│   ├── instagram_post.py    # Public Instagram embed parser & exporter
│   ├── limits.py            # Single-job concurrency semaphore
│   ├── job_settings.py      # Relay URL & strict job payload validation
│   ├── remote_jobs.py       # Hosted queue client & offline fallback
│   ├── owner_worker.py      # Outbound Windows/residential 720p worker
│   ├── relay.py             # Optional Render Starlette job queue
│   └── r2_storage.py        # Optional Cloudflare R2 offload (>128 MB videos)
├── assets/                  # UI stylesheet and inline SVGs
├── docs/                    # GitHub Pages client-side Browser Capture app
├── scripts/                 # Windows worker & auto-start helpers
└── tests/                   # Unit & Streamlit AppTest suite
```

---

## Fast extraction, Word notes, and video downloads

- **Fast mode (storyboard → 720p capture):** Scans YouTube storyboard sprite sheets first and grabs only candidate slide timestamps at 720p via FFmpeg, falling back automatically to the full download path if needed.
- **Word export (`slides.docx`):** Exports one editable Word document with extracted text from every unique slide, timestamps, and clickable YouTube links.
- **Optional Gemini Vision OCR:** Set `GEMINI_API_KEY` (and optional `GEMINI_OCR_MODEL`, default `gemini-2.0-flash`) in Streamlit Secrets or environment variables for better math and handwriting transcription, with automatic per-slide fallback to Tesseract.
- **Optional video download (`MP4`):** Prefers H.264 (`avc1`) 720p MP4 with M4A audio. Direct Streamlit mode has no 128 MB cap; the optional Render relay caps single files at 128 MB.
- **Optional large-video offload (> 128 MB):** Install `boto3` on the worker host and set `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, and `R2_BUCKET` to upload larger videos directly to Cloudflare R2 and return a 1-hour presigned link.

---

## Default Streamlit-only vs. optional Render queue

- **Default (`SLIDENOTES_QUEUE=0`):** Everything runs directly inside Streamlit (no Render or worker needed).
- **Optional Render queue (`SLIDENOTES_QUEUE=1`):** Routes YouTube links through [slidenotes/relay.py](slidenotes/relay.py) to your Windows `owner_worker.py` (uses a residential IP to avoid YouTube `403` blocks on cloud servers).
  - Queue accepts up to 4 active jobs and 8 submissions per rolling hour; links expire after 1 hour or a restart.
  - If the worker is offline, Streamlit automatically falls back to the storyboard draft + Browser Capture handoff.
  - On hosted containers (`HOSTED=1`), OCR defaults to 2 concurrent workers (override with `SLIDENOTES_OCR_WORKERS`).

---

## Owner controls on Windows

From the repository root in PowerShell:

```powershell
.\scripts\manage-worker.ps1 status
.\scripts\manage-worker.ps1 start
.\scripts\manage-worker.ps1 stop
```

To start the worker silently on every Windows login (no terminal needed):

```powershell
.\scripts\setup-autostart.ps1 install
.\scripts\setup-autostart.ps1 uninstall
```

Keep the ignored `.worker/` directory private—it stores your local token and logs. A different PC needs its own credential and matching SHA-256 verifier in `relay.py`.

---

## Local development

Install Python 3.13, FFmpeg (including `ffprobe`), Node.js 24, and Tesseract English on `PATH`, then run:

```sh
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m streamlit run app.py
```

---

## Capture settings

Start with half-second sampling and a half-second lead. A pause of two samples generally produces a capture; continuous changes get checkpoints every ten seconds. Long recordings widen the sampling interval automatically to fit temporary storage. Lower sensitivity for cursor movement or noise. Only use content you have permission to save.
