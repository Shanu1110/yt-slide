import time
import streamlit as st
import requests
from job_settings import BASE, validated


def remote_job(url,options,job):
    """Run in the background so a sleeping relay never blocks the app UI."""
    from app import _update_job, _validate_youtube_url
    try:
        data=validated(dict(options,video=_validate_youtube_url(url).split("=")[-1]))
        response=requests.post(BASE+"/jobs",json=data,timeout=100)
        if response.status_code==429:
            _update_job(job,status="error",message="The free queue is full. Try again later.")
            return
        response.raise_for_status()
        key=response.json()["id"]
        endpoint=BASE+"/jobs/"+key
        started=time.monotonic()
        failures=0
        while True:
            if job["cancel_event"].wait(3):
                requests.delete(endpoint,timeout=10)
                _update_job(job,status="cancelled",message="Job cancelled.")
                return
            try:
                status=requests.get(endpoint,timeout=20)
                status.raise_for_status()
                current=status.json()
                failures=0
            except requests.RequestException:
                failures+=1
                if failures>5:
                    raise
                continue
            state=current["state"]
            if state=="queued" and time.monotonic()-started>120:
                availability=requests.get(BASE+"/health",timeout=15).json()
                if not availability["online"]:
                    requests.delete(endpoint,timeout=10)
                    _update_job(job,status="error",message="The 720p processor is offline. Please try later.")
                    return
            if state=="complete":
                _update_job(job,status="downloads",message=current["message"],files=sorted(current["files"]),remote_id=key)
                return
            if state in ("cancelled","error"):
                _update_job(job,status=state,message=current["message"])
                return
            _update_job(job,stage=current["message"],progress=current["progress"])
    except Exception:
        _update_job(job,status="error",message="The free processing service could not be reached. Try again in a few minutes.")


def show_downloads(job):
    st.success(job["message"])
    st.caption("Save your files now. Private download links expire in one hour or when the service restarts.")
    for index in range(0,len(job["files"]),2):
        pdf,ppt=job["files"][index:index+2]
        left,right=st.columns(2)
        prefix=BASE+"/files/"+job["remote_id"]+"/"
        suffix = f" · Part {index//2+1}" if len(job["files"]) > 2 else ""
        left.link_button("Download PowerPoint" + suffix,prefix+ppt,width="stretch")
        right.link_button("Download PDF" + suffix,prefix+pdf,width="stretch")
