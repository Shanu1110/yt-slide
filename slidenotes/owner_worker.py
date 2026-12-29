"""Single outbound worker. Start from the project root, never from a public upload."""
import logging
import os
from pathlib import Path
import re
import threading
import time

import requests

os.environ["HOSTED"] = "1"
from app import _process_video_job
from slidenotes.job_settings import BASE, validated
from slidenotes.r2_storage import r2_configured, upload_large_video

ROOT = Path(__file__).resolve().parent.parent / ".worker"
SESSION = requests.Session()
SESSION.headers["Authorization"] = (ROOT / "token").read_text().strip()
# Single worker, one short-lived entry. Never reuse relay keys or user uploads.
_recent = {}


def expire():
    if time.monotonic() >= _recent.get("until", 0):
        _recent.clear()
logging.basicConfig(filename=ROOT / "worker.log",level=logging.INFO,
                    format="%(asctime)s %(message)s")


def call(method, path, **kwargs):
    response = SESSION.request(method, BASE + path, allow_redirects=False, timeout=(15,100), **kwargs)
    if response.status_code == 410:
        raise InterruptedError()
    if not 200 <= response.status_code < 300:
        raise RuntimeError(f"Relay returned {response.status_code}")
    return response


def work(ticket):
    key = ticket["id"]
    if not re.fullmatch("[a-f0-9]{48}", key):
        raise ValueError("Invalid job reference")
    options = validated(ticket["data"])
    signature = options.copy()
    url = "https://www.youtube.com/watch?v=" + options.pop("video")
    path = "/work/" + key
    job = dict(lock=threading.Lock(),cancel_event=threading.Event(),status="running",
               stage="starting",message="",progress=None,result=None)
    def report(message, progress=None, state="running", video_url=None):
        payload = dict(state=state, message=message, progress=progress)
        if video_url:
            payload["video_url"] = video_url
        call("POST", path, json=payload)

    expire()
    if _recent.get("signature") == signature:
        try:
            report("Reusing a recent identical 720p export", .9)
            for name, data in _recent["files"]:
                call("PUT", path + "/" + name, data=data)
            report(_recent["message"] + " (recent export)", 1, "complete")
            logging.info("Completed from recent export")
        except InterruptedError:
            logging.info("Job cancelled")
        except (requests.RequestException,RuntimeError):
            report("Could not transfer both files. Please retry.",state="error")
        return
    thread = threading.Thread(target=_process_video_job,args=(url,options,job),daemon=True)
    thread.start()
    try:
        last = ""
        failures = 0
        while thread.is_alive():
            thread.join(2)
            if not thread.is_alive():
                break
            with job["lock"]:
                stage,progress,msg=job["stage"],job["progress"],job["message"]
            if stage!=last:
                logging.info("Stage %s",stage)
                last=stage
            try:
                report(stage.capitalize() + (" · "+msg if msg else ""),progress)
                failures=0
            except (requests.RequestException,RuntimeError):
                failures+=1
                if failures>5:
                    raise
        if job["status"]!="complete":
            report(job["message"],state="error")
            return
        result=job["result"]
        total_uploads = len(result["parts"]) * 2
        docx_file = result.get("docx")
        video_file = result.get("video")
        if docx_file and docx_file.is_file():
            total_uploads += 1
        video_note = ""
        video_url = None
        upload_video = None
        if video_file and video_file.is_file():
            if video_file.stat().st_size <= 128 * 1024**2:
                upload_video = video_file
                total_uploads += 1
            elif r2_configured():
                try:
                    report(f"Uploading large video ({video_file.stat().st_size / 1024**2:.1f} MB) to R2", 0.9)
                    video_url = upload_large_video(video_file, key)
                except Exception as r2_err:
                    logging.warning("R2 upload failed: %s", type(r2_err).__name__)
                    video_note = " · Large video upload failed"
            else:
                video_note = " · Video exceeded 128 MB hosted limit"
        uploaded = 0

        def upload_file(local_path, remote_name):
            nonlocal uploaded
            for attempt in range(3):
                try:
                    with local_path.open("rb") as stream:
                        call("PUT", path + "/" + remote_name, data=stream)
                    break
                except (requests.RequestException, RuntimeError):
                    if attempt == 2:
                        raise
                    time.sleep(3)
            uploaded += 1
            return uploaded / max(1, total_uploads)

        for number,(_,_,ppt,pdf) in enumerate(result["parts"],1):
            report(f"Sending part {number} of {len(result['parts'])}", uploaded / max(1, total_uploads))
            for file in (ppt,pdf):
                upload_file(file, f"part-{number:03d}"+file.suffix)
        cached_extras = []
        if docx_file and docx_file.is_file() and docx_file.stat().st_size <= 128 * 1024**2:
            report("Sending Word text notes", uploaded / max(1, total_uploads))
            upload_file(docx_file, "slides.docx")
            cached_extras.append(("slides.docx", docx_file))
        if upload_video is not None:
            report(f"Sending video ({upload_video.stat().st_size / 1024**2:.1f} MB)", uploaded / max(1, total_uploads))
            upload_file(upload_video, "video" + upload_video.suffix)
        final_message = job["message"] + video_note
        report(final_message, 1, "complete", video_url=video_url)
        logging.info("Completed %s",final_message)
        logging.info("Stage seconds %s",result["timings"])
        if len(result["parts"]) == 1:
            ppt, pdf = result["parts"][0][2:]
            cache_items = [("part-001"+p.suffix, p) for p in (ppt, pdf)] + cached_extras
            if sum(p.stat().st_size for _, p in cache_items) <= 32 * 1024**2:
                _recent.update(signature=signature, until=time.monotonic()+900,
                               message=final_message,
                               files=[(name, p.read_bytes()) for name, p in cache_items])
    except InterruptedError:
        logging.info("Job cancelled")
    except Exception as error:
        logging.warning("Job failed: %s",type(error).__name__)
        report("Could not transfer all files. Please retry.",state="error")
    finally:
        job["cancel_event"].set()
        thread.join()
        if job.get("result"):
            job["result"]["exports"].cleanup()


if __name__=="__main__":
    logging.info("Worker started")
    while not (ROOT/"stop").exists():
        expire()
        try:
            reply=call("POST","/work")
            if reply.status_code==200:
                logging.info("New job")
                work(reply.json())
            else:
                time.sleep(4)
        except Exception as exc:
            logging.warning("Relay connection: %s",type(exc).__name__)
            time.sleep(20)
    logging.info("Worker stopped")
