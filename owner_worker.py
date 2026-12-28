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
from job_settings import BASE, validated

ROOT = Path(__file__).resolve().parent / ".worker"
SESSION = requests.Session()
SESSION.headers["Authorization"] = (ROOT / "token").read_text().strip()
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
    url = "https://www.youtube.com/watch?v=" + options.pop("video")
    path = "/work/" + key
    job = dict(lock=threading.Lock(),cancel_event=threading.Event(),status="running",
               stage="starting",message="",progress=None,result=None)
    def report(message, progress=None, state="running"):
        call("POST",path,json=dict(state=state,message=message,progress=progress))

    thread = threading.Thread(target=_process_video_job,args=(url,options,job),daemon=True)
    thread.start()
    try:
        last = ""
        failures = 0
        while thread.is_alive():
            thread.join(5)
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
        for number,(_,_,ppt,pdf) in enumerate(result["parts"],1):
            report(f"Sending part {number} of {len(result['parts'])}",(number-1)/len(result["parts"]))
            for file in (ppt,pdf):
                for attempt in range(3):
                    try:
                        with file.open("rb") as stream:
                            call("PUT",path+f"/part-{number:03d}"+file.suffix,data=stream)
                        break
                    except (requests.RequestException,RuntimeError):
                        if attempt==2:
                            raise
                        time.sleep(3)
        report(job["message"],1,"complete")
        logging.info("Completed %s",job["message"])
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
