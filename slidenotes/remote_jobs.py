import re
import time
import streamlit as st
import requests
from slidenotes.job_settings import BASE, validated


def _run_storyboard_fallback(url, options, job):
    from app import _process_video_job, _update_job
    _update_job(job, stage="worker offline — building storyboard draft", progress=None, message="")
    fallback_opts = dict(options, storyboard_draft_only=True)
    _process_video_job(url, fallback_opts, job)


def remote_job(url, options, job):
    """Run in the background so a sleeping relay never blocks the app UI."""
    from app import _update_job, _validate_youtube_url
    try:
        data = validated(dict(options, video=_validate_youtube_url(url).split("=")[-1]))
        try:
            health = requests.get(BASE + "/health", timeout=8).json()
            if not health.get("online"):
                _run_storyboard_fallback(url, options, job)
                return
        except requests.RequestException:
            _run_storyboard_fallback(url, options, job)
            return
        response = requests.post(BASE + "/jobs", json=data, timeout=100)
        if response.status_code == 429:
            _update_job(job, status="error", message="The free queue is full. Try Browser Capture or Upload MP4.")
            return
        response.raise_for_status()
        key = response.json()["id"]
        endpoint = BASE + "/jobs/" + key
        started = time.monotonic()
        failures = 0
        while True:
            if job["cancel_event"].wait(3):
                requests.delete(endpoint, timeout=10)
                _update_job(job, status="cancelled", message="Job cancelled.")
                return
            try:
                status = requests.get(endpoint, timeout=20)
                status.raise_for_status()
                current = status.json()
                failures = 0
            except requests.RequestException:
                failures += 1
                if failures > 5:
                    raise
                continue
            state = current["state"]
            if state == "queued" and time.monotonic() - started > 120:
                availability = requests.get(BASE + "/health", timeout=15).json()
                if not availability["online"]:
                    requests.delete(endpoint, timeout=10)
                    _run_storyboard_fallback(url, options, job)
                    return
            if state == "complete":
                _update_job(
                    job,
                    status="downloads",
                    message=current["message"],
                    files=sorted(current["files"]),
                    remote_id=key,
                    video_url=current.get("video_url"),
                )
                return
            if state in ("cancelled", "error"):
                _update_job(job, status=state, message=current["message"])
                return
            _update_job(job, stage=current["message"], progress=current["progress"])
    except Exception:
        _run_storyboard_fallback(url, options, job)


def show_downloads(job):
    st.success(job["message"])
    st.caption("Save your files now. Private download links expire in one hour or when the service restarts.")
    prefix = BASE + "/files/" + job["remote_id"] + "/"
    files = job["files"]
    parts = {}
    for name in files:
        match = re.fullmatch(r"part-([0-9]{3})\.(pdf|pptx)", name)
        if match:
            parts.setdefault(match[1], {})[match[2]] = name
    for part_id in sorted(parts):
        group = parts[part_id]
        suffix = f" · Part {int(part_id)}" if len(parts) > 1 else ""
        left, right = st.columns(2)
        if "pptx" in group:
            left.link_button("Download PowerPoint" + suffix, prefix + group["pptx"], width="stretch")
        if "pdf" in group:
            right.link_button("Download PDF" + suffix, prefix + group["pdf"], width="stretch")
    extras = [
        ("Download Word (.docx)" if name == "slides.docx" else f"Download Video ({name.rsplit('.', 1)[-1].upper()})", prefix + name)
        for name in files
        if name == "slides.docx" or name.startswith("video.")
    ]
    if job.get("video_url") and not any(name.startswith("video.") for name in files):
        extras.append(("Download Video", job["video_url"]))
    if extras:
        cols = st.columns(len(extras))
        for col, (label, link) in zip(cols, extras):
            col.link_button(label, link, width="stretch")
