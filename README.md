# SlideNotes

[Open SlideNotes](https://shanu-slidenotes.streamlit.app/) and paste a public YouTube tutorial you have permission to process. Keep the tab open while processing. Select the PowerPoint or PDF link for each part. Slide images are screenshots, not editable text. OCR is optional.

## Default Streamlit-only workflow

SlideNotes runs **directly inside Streamlit** by default (`SLIDENOTES_QUEUE=0`)—no Render relay or separate owner computer is required.

- YouTube links use two-pass fast extraction (storyboard sprite sheets → sparse 720p capture) with automatic fallback to full 720p download.
- Outputs include PowerPoint (`.pptx`), PDF (`.pdf`), one editable Word file (`slides.docx`) with parallel OCR text from unique slides, and optional H.264 720p MP4 video with audio.
- Optional **Gemini Vision OCR** can be enabled by adding `GEMINI_API_KEY` (and optional `GEMINI_OCR_MODEL`, default `gemini-2.0-flash`) in **Streamlit Cloud Secrets** or environment variables.
- Instagram posts and MP4 uploads (up to 300 MB) also run directly in Streamlit.
- On hosted Streamlit containers (`HOSTED=1`), OCR defaults to 2 concurrent workers to stay safely within free-tier RAM (override with `SLIDENOTES_OCR_WORKERS`).

## Optional Render queue fallback

If YouTube blocks or rate-limits Streamlit Cloud's datacenter IP for your videos, you can optionally re-enable the Render relay + Windows worker by setting `SLIDENOTES_QUEUE=1` (environment variable or Streamlit Secrets).

- The Render service runs a single queue process with temporary storage. It accepts up to four active jobs and eight submissions per rolling hour. Links work for anyone who has the URL and expire after one hour or a service restart. Do not use private or confidential material.
- An owner-operated computer claims jobs via outgoing HTTPS, validates the ID and options again, and fetches a public native 720p stream. No visitor credentials or session cookies are required. The video never goes through the relay unless requested and within the 128 MB cap (or offloaded via optional Cloudflare R2).
- The processor runs one job at a time. The computer must be awake and online. Requests may fail if YouTube restricts the stream or if the video lacks a supported 720p format. Some tutorials have no usable public track.
- Jobs are limited to 2 GB per link and six hours per section. Uploaded MP4s have a 300 MB limit. Unique slides keeps the final state of each detected page in one PDF and one PowerPoint. Every step preserves intermediate captures in numbered pairs of up to 100. Free-tier compute hours, disk space, and outbound transfer quotas still apply. Monitor them in the hosting dashboard.

## Owner controls on Windows

From the project directory in PowerShell, run one of the following.

~~~powershell
.\manage-worker.ps1 status
.\manage-worker.ps1 start
.\manage-worker.ps1 stop
~~~

Start is required after a restart or sign-out. Stop waits for the current request. Changes to the processor code take effect after stopping and starting the worker. Keep the ignored .worker directory private. It contains the unique local token and logs. Never commit or share the token. An installation on a different PC requires new credentials and a corresponding verifier in relay.py. The public verifier is a SHA-256 digest of a randomly generated 48-byte secret encoded as hexadecimal text.

## Local development

Install Python 3.13, FFmpeg including ffprobe, Node.js 24 and Tesseract English. Place executables on PATH. Then run:

~~~sh
python -m pip install -r requirements.txt
python -m unittest test_app test_relay test_instagram
python -m streamlit run app.py
~~~

Streamlit-only mode is the default everywhere (`SLIDENOTES_QUEUE=0`). Set `SLIDENOTES_QUEUE=1` only if you want to route YouTube jobs through your own Render relay and Windows worker. A fork should configure its own `BASE` in `job_settings.py` and its own authentication verifier before enabling a public queue. The root `Dockerfile` deploys only the optional relay. The Streamlit entry point is `app.py`.

## Fast extraction, Word notes, and video downloads

- **Fast mode (storyboard → 720p capture):** On YouTube **Unique slides** runs (when video download is off), SlideNotes scans YouTube's storyboard sprite sheets first and fetches only candidate slide timestamps at 720p via FFmpeg. If a storyboard or direct stream is unavailable or seeking fails, it falls back automatically to the full 720p download path.
- **Word export (`slides.docx`):** Exports one editable Word document containing extracted text from every unique slide with timestamps and clickable YouTube links. Uses parallel Tesseract OCR locally by default.
- **Optional better OCR for math & handwriting:** Set `GEMINI_API_KEY` (and optionally `GEMINI_OCR_MODEL`, default `gemini-2.0-flash`) on the processing host to transcribe slides via Gemini Vision REST API, with automatic per-slide fallback to Tesseract on errors.
- **Optional video download (`MP4`):** Prefers H.264 (`avc1`) 720p MP4 with M4A audio for player compatibility. On the hosted relay, videos up to 128 MB transfer directly through Render.
- **Optional large-video offload (> 128 MB):** Install `boto3` on the worker host and set `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, and `R2_BUCKET` to upload larger videos directly to Cloudflare R2 and return a 1-hour presigned download link.

## Capture settings

Start with half-second sampling and a half-second lead. A pause of two samples generally produces a capture. Continuous changes get checkpoints every ten seconds. The app widens the sampling interval on long recordings to fit temporary storage. Lower sensitivity for cursor movement or noise. A webcam mask ignores edits in that region too. Short flashes and content hidden by speakers can be missed. The image dimensions may shrink slightly when black borders are trimmed.

## Instagram photos

Choose Instagram post and paste public instagram.com/p/ links, one per line. SlideNotes reads the public embed and preserves each photo in post order, including repeated photos. Videos are skipped. The PDF fits each page to its photo. PowerPoint fits all photos without cropping. Access depends on Instagram allowing public embeds. This feature does not use account credentials. Combine up to 10 posts and 100 MB per batch, with 20 photos and 60 MB per post. Repeated links repeat photos. JPEG and PNG files are preserved when orientation permits. WebP and rotated images use lossless PNG conversion. If an entire post fails, the batch stops and identifies the problem post.
