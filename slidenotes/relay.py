"""Single-instance temporary job queue. No videos or owner credentials are stored here."""
import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import tempfile
import time
from collections import deque
from pathlib import Path

from starlette.applications import Starlette
from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from slidenotes.job_settings import validated
from slidenotes.r2_storage import is_valid_video_url

TOKEN_HASH = "2a16da8e661a2d3ed207408fe3aa03476ff88a36103655f22415f7ab4fb22006"
ROOT = Path(tempfile.mkdtemp(prefix="slidenotes-"))
jobs = {}
recent = deque()
last_seen = 0
now = time.monotonic
PUBLIC = "https://shanu-slidenotes.streamlit.app/"


def prune():
    while recent and recent[0] < now() - 3600:
        recent.popleft()
    for key, job in list(jobs.items()):
        if job["state"] == "running" and now() - job["updated"] > 300:
            job.update(state="error", message="The processor disconnected. Please retry.", updated=now())
        if now() - job["updated"] > 3600:
            jobs.pop(key)
            shutil.rmtree(ROOT / key, ignore_errors=True)


def auth(request):
    token = request.headers.get("authorization", "")
    return hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(), TOKEN_HASH)


async def body(request):
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 4096:
            raise ValueError()
    data = json.loads(raw)
    if type(data) != dict:
        raise ValueError()
    return data


async def home(request):
    video = request.query_params.get("video", "")
    return RedirectResponse(PUBLIC + ("?video=" + video if re.fullmatch(r"[\w-]{11}", video) else ""))


async def health(request):
    prune()
    return JSONResponse({"online":now()-last_seen < 110, "version":1})


async def submit(request):
    prune()
    try:
        data = validated(await body(request))
    except (ValueError, TypeError, KeyError):
        return Response(status_code=400)
    if len(recent) >= 8 or sum(j["state"] in ("queued","running") for j in jobs.values()) >= 4:
        return Response(status_code=429)
    key = secrets.token_hex(24)
    recent.append(now())
    jobs[key] = dict(state="queued", data=data, updated=now(), message="Waiting for the 720p processor", files=[])
    return JSONResponse({"id":key})


async def status(request):
    prune()
    job = jobs.get(request.path_params["key"])
    if job is None:
        return Response(status_code=404)
    if request.method == "DELETE":
        job.update(state="cancelled",updated=now())
        return Response(status_code=204)
    payload = {k:job.get(k) for k in ("state","message","progress","files")}
    if job.get("video_url"):
        payload["video_url"] = job["video_url"]
    return JSONResponse(payload, headers={"Cache-Control":"no-store"})


async def claim(request):
    global last_seen
    if not auth(request):
        return Response(status_code=403)
    for _ in range(25):
        last_seen = now()
        prune()
        for key, job in jobs.items():
            if job["state"] == "queued":
                if await request.is_disconnected():
                    return Response(status_code=204)
                if job["state"] != "queued":
                    break
                (ROOT / key).mkdir(exist_ok=True)
                job.update(state="running", updated=now(), message="Starting native 720p extraction")
                return JSONResponse(dict(id=key, data=job["data"]))
        await asyncio.sleep(1)
    return Response(status_code=204)


async def update(request):
    global last_seen
    if not auth(request):
        return Response(status_code=403)
    last_seen = now()
    key = request.path_params["key"]
    job = jobs.get(key)
    if not job or job["state"] != "running":
        return Response(status_code=410)
    name = request.path_params.get("name")
    if name:
        if not re.fullmatch(r"(part-[0-9]{3}\.(pdf|pptx)|slides\.docx|video\.(mp4|webm))",name):
            return Response(status_code=400)
        dst = ROOT / key / name
        tmp = dst.with_suffix(".partial-"+secrets.token_hex(6))
        try:
            with tmp.open("wb") as f:
                async for chunk in request.stream():
                    if f.tell()+len(chunk)>128*1024**2:
                        return Response(status_code=413)
                    f.write(chunk)
            os.replace(tmp,dst)
            if name not in job["files"]:
                job["files"].append(name)
        finally:
            tmp.unlink(missing_ok=True)
        job["updated"] = now()
    else:
        data = await body(request)
        state = data.get("state","running")
        if state not in ("running","complete","error"):
            return Response(status_code=400)
        video_url = data.get("video_url")
        if video_url is not None and not is_valid_video_url(video_url):
            return Response(status_code=400)
        updates = dict(state=state, updated=now(), message=str(data.get("message",""))[:200],
                       progress=data.get("progress"))
        if video_url is not None:
            updates["video_url"] = video_url
        job.update(**updates)
    return Response(status_code=204)


async def download(request):
    prune()
    key,name = request.path_params["key"],request.path_params["name"]
    job = jobs.get(key)
    if not job or name not in job["files"] or job["state"]=="cancelled":
        return Response(status_code=404)
    return FileResponse(ROOT/key/name,filename="SlideNotes-"+name,headers={"Cache-Control":"private, no-store"})


app = Starlette(routes=[
    Route("/",home), Route("/health",health),
    Route("/jobs",submit,methods=["POST"]),
    Route("/jobs/{key}",status,methods=["GET","DELETE"]),
    Route("/files/{key}/{name}",download),
    Route("/work",claim,methods=["POST"]),
    Route("/work/{key}",update,methods=["POST"]),
    Route("/work/{key}/{name}",update,methods=["PUT"]),
])
