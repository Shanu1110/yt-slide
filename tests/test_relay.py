import asyncio
import hashlib
import json
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from slidenotes import relay
from slidenotes.job_settings import validated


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
                    dict(extract_ocr="yes"), dict(frame_interval=0),
                    dict(fast_storyboard="yes"), dict(export_docx=1), dict(include_video=None)]:
            with self.assertRaises(ValueError):
                validated({**settings(),**bad})
        self.assertEqual(validated({**settings(),"upload":"unexpected"}),settings())
        extras = dict(fast_storyboard=True, export_docx=True, include_video=False)
        self.assertEqual(validated({**settings(), **extras}), {**settings(), **extras})

    async def test_flow(self):
        res=await relay.submit(request(settings()))
        key=json.loads(res.body)["id"]
        self.assertEqual((await relay.claim(request(token="wrong"))).status_code,403)
        claim=json.loads((await relay.claim(request())).body)
        self.assertEqual(claim["data"],settings())
        for bad_name in ("../foo", "video.exe", "evil.docx", "part-01.pdf"):
            self.assertEqual((await relay.update(request(b"test",key,bad_name))).status_code,400)
        for name in ("part-001.pptx", "part-001.pdf", "slides.docx", "video.mp4"):
            self.assertEqual((await relay.update(request(b"test",key,name))).status_code,204)
            self.assertEqual((await relay.download(request(key="other",name=name))).status_code,404)
            self.assertEqual((await relay.download(request(key=key,name=name))).path.read_bytes(),b"test")
        await relay.update(request(dict(state="complete",message="done"),key))
        result=json.loads((await relay.status(request(key=key,method="GET"))).body)
        self.assertEqual(result["state"],"complete")
        self.assertEqual(len(result["files"]),4)
        self.assertNotIn("data",result)
        self.assertNotIn("video_url",result)

    async def test_video_url_validation(self):
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        import os
        from slidenotes import r2_storage

        res = await relay.submit(request(settings()))
        key = json.loads(res.body)["id"]
        await relay.claim(request())
        for bad_url in (
            "http://acct.r2.cloudflarestorage.com/bucket/video.mp4",
            "https://evil.example.com/video.mp4",
            "javascript:alert(1)",
        ):
            self.assertEqual((await relay.update(request(dict(state="running", message="x", video_url=bad_url), key))).status_code, 400)
        good_url = "https://abc123.r2.cloudflarestorage.com/slidenotes/" + key + "/video.mp4?X-Amz-Signature=ok"
        self.assertEqual((await relay.update(request(dict(state="complete", message="ok", video_url=good_url), key))).status_code, 204)
        result = json.loads((await relay.status(request(key=key, method="GET"))).body)
        self.assertEqual(result["video_url"], good_url)

        fake_client = MagicMock()
        fake_client.generate_presigned_url.return_value = good_url
        fake_boto3 = SimpleNamespace(client=MagicMock(return_value=fake_client))
        env = dict(R2_ACCOUNT_ID="abc123", R2_ACCESS_KEY_ID="ak", R2_SECRET_ACCESS_KEY="sk", R2_BUCKET="mybucket")
        with patch.dict(os.environ, env, clear=False), patch.dict("sys.modules", {"boto3": fake_boto3}):
            self.assertTrue(r2_storage.r2_configured())
            self.assertEqual(r2_storage.upload_large_video(Path("dummy.mp4"), key), good_url)
            fake_client.upload_file.assert_called_once()

    async def test_cancel_and_limit(self):
        for _ in range(4):
            res=await relay.submit(request(settings()))
        self.assertEqual((await relay.submit(request(settings()))).status_code,429)
        key=json.loads(res.body)["id"]
        await relay.status(request(key=key,method="DELETE"))
        self.assertEqual((await relay.update(request({},key))).status_code,410)
