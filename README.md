# SlideNotes

Convert a tutorial you have permission to process into a widescreen PowerPoint deck and landscape PDF. The slides are screenshots. Optional English OCR adds searchable text to the PDF, speaker notes to PowerPoint and a plain text download.

## Run locally

Install Python 3.12 or 3.13, FFmpeg (including ffprobe), and Tesseract with English language data. Put the executables on PATH.

~~~sh
python -m pip install -r requirements.txt
python -m streamlit run app.py
~~~

Run tests with `python -m unittest test_app`. The default profile limits recordings to six hours per run, 300 MB per MP4 upload and 2 GB per YouTube download. Set HOSTED=0 only on a personal machine for higher limits.

## Deploy on Streamlit Community Cloud

Choose this GitHub repository, branch main, entry file app.py and Python 3.12. packages.txt supplies system dependencies. No API keys are required. The app processes one job at a time per process. Large files, OCR and concurrent sessions can exceed free hosting resources.

## Capture settings

Sampling adjusts to the duration and available temporary disk, up to three seconds per sample. Longer recordings can be processed in sections with original timestamps. The full source must fit the input limits. Every detected capture is exported in order. Each numbered PowerPoint and PDF pair holds up to 100 slides. Select each part for download without rerunning extraction.

Start at half-second sampling and a half-second lead. A pause of two samples generally produces a capture. Continuous changes get checkpoints every ten seconds. Lower sensitivity for cursor movement or camera noise. A fixed webcam corner mask ignores changes there and can hide important edits from detection. It does not erase the speaker from the screenshot. Quick flashes and obscured content may be missed.

## Privacy and availability

The server processes video files in a temporary job folder and removes it on normal job exit. Preview images and export files use temporary session storage. Clear results or start another job to remove them. Uploads and downloads can remain in session memory. Download files to your device before leaving. There is no permanent export library. Use local mode for confidential material. YouTube may block hosted requests or require additional runtime support. Use an authorized MP4 if that happens.

## Browser capture

If YouTube refuses the server request, open [browser capture](https://shanu1110.github.io/yt-slide/) in desktop Chrome or Edge. Open the video, set playback quality to 720p, then share only that tab. Play it full screen. Stop sharing to finish. Save the PDF and PowerPoint parts before closing the page. No audio or video is uploaded. Capture depends on actual playback quality, tab dimensions, browser permissions and timing. It cannot restore detail from a low-resolution stream.

The static site in docs uses browser bundles from jspdf and pptxgenjs. The hosted Python app accepts YouTube streams of 360p through 720p and never exports storyboard thumbnails.
