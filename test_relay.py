import asyncio
import hashlib
import json
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import relay
from job_settings import validated


def settings():
    return dict(video="-8gXWpRjVY8", frame_interval=.5, pre_change_seconds=.5,
                sensitivity=5, start_seconds=0, end_seconds=0,
                filter_faces=True, trim_borders=True, enable_perspective=False,
                deduplicate=True, ignore_presenter=True, extract_ocr=False,
                presenter_location="auto")


class Request(SimpleNamespace):
    async def stream(self):
        yield self.payload

    async def is_disconnected(self):
        return False


def request(data=None, key=None, name=None, token="unit-test", method="POST"):
    return Request(headers={"authorization":token},path_params={"key":key, "name":name},
                   method=method,payload=data if isinstance(data,bytes) else json.dumps(data).encode())


class TestRelay(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        auth=patch.object(relay,"TOKEN_HASH",hashlib.sha256(b"unit-test").hexdigest())
        auth.start()
        self.addCleanup(auth.stop)
        relay.jobs.clear()
        relay.recent.clear()

    async def asyncTearDown(self):
        for job in relay.jobs.values():
            job["state"]="cancelled"
            job["updated"]=relay.now()-3601
        relay.prune()

    def test_validation(self):
        for bad in [dict(video="https://example.com"),dict(sensitivity=11),dict(start_seconds=-1),
                    dict(extract_ocr="yes"), dict(frame_interval=0)]:
            with self.assertRaises(ValueError):
                validated({**settings(),**bad})
        self.assertEqual(validated({**settings(),"upload":"unexpected"}),settings())

    async def test_flow(self):
        res=await relay.submit(request(settings()))
        key=json.loads(res.body)["id"]
        self.assertEqual((await relay.claim(request(token="wrong"))).status_code,403)
        claim=json.loads((await relay.claim(request())).body)
        self.assertEqual(claim["data"],settings())
        self.assertEqual((await relay.update(request(b"test",key,"../foo"))).status_code,400)
        for ext in ("pptx","pdf"):
            name=f"part-001.{ext}"
            self.assertEqual((await relay.update(request(b"test",key,name))).status_code,204)
            self.assertEqual((await relay.download(request(key="other",name=name))).status_code,404)
            self.assertEqual((await relay.download(request(key=key,name=name))).path.read_bytes(),b"test")
        await relay.update(request(dict(state="complete",message="done"),key))
        result=json.loads((await relay.status(request(key=key,method="GET"))).body)
        self.assertEqual(result["state"],"complete")
        self.assertEqual(len(result["files"]),2)
        self.assertNotIn("data",result)

    async def test_cancel_and_limit(self):
        for _ in range(4):
            res=await relay.submit(request(settings()))
        self.assertEqual((await relay.submit(request(settings()))).status_code,429)
        key=json.loads(res.body)["id"]
        await relay.status(request(key=key,method="DELETE"))
        self.assertEqual((await relay.update(request({},key))).status_code,410)
