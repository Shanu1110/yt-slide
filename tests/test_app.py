import io
import tempfile
import threading
from pathlib import Path
import unittest

import cv2
import numpy as np
from pptx import Presentation
import app


class TestSlides(unittest.TestCase):
    def test_youtube_defaults_to_unique_full_frames(self):
        from streamlit.testing.v1 import AppTest

        ui = AppTest.from_file(str(Path(__file__).resolve().parent.parent / "app.py")).run(timeout=30)
        self.assertFalse(ui.exception)
        self.assertEqual(ui.radio(key="sources").value, "YouTube")
        self.assertEqual(ui.radio(key="modes").value, "Unique slides")
        trim = next(c for c in ui.checkbox if c.label == "Trim black letterbox borders")
        self.assertFalse(trim.value)
        docx_box = next(c for c in ui.checkbox if c.label == "Include Word file (.docx) with slide text")
        self.assertTrue(docx_box.value)
        video_box = next(c for c in ui.checkbox if c.label == "Also download video (MP4)")
        self.assertFalse(video_box.value)
        fast_box = next(c for c in ui.checkbox if c.label == "Fast mode (storyboard → 720p capture)")
        self.assertTrue(fast_box.value)

    def test_docx_export_and_parallel_ocr(self):
        from docx import Document

        with tempfile.TemporaryDirectory() as root:
            paths = []
            for label in ("SLIDE ALPHA", "SLIDE BETA"):
                img = np.full((240, 640, 3), 255, np.uint8)
                cv2.putText(img, label, (40, 140), cv2.FONT_HERSHEY_SIMPLEX, 2.0, (0, 0, 0), 4)
                p = Path(root) / f"{label.replace(' ', '_')}.jpg"
                cv2.imwrite(str(p), img)
                paths.append(p)
            texts = app.extract_ocr_parallel(paths)
            self.assertEqual(len(texts), 2)
            self.assertIn("ALPHA", texts[0].upper())
            self.assertIn("BETA", texts[1].upper())

            slide_rows = [(0.0, paths[0], texts[0]), (12.5, paths[1], "")]
            raw_docx = app.create_docx(slide_rows, source_url="https://youtu.be/-8gXWpRjVY8")
            doc = Document(io.BytesIO(raw_docx))
            joined = "\n".join(p.text for p in doc.paragraphs)
            self.assertIn("Slide 1 — 00:00", joined)
            self.assertIn("Slide 2 — 00:12.5", joined)
            self.assertIn("ALPHA", joined.upper())
            self.assertIn("No readable text detected", joined)
            rel_targets = [r._target for r in doc.part.rels.values() if r.reltype.endswith("/hyperlink")]
            self.assertTrue(any("&t=12s" in t for t in rel_targets))

    def test_storyboard_slicing_and_format_selection(self):
        sheet = np.zeros((200, 320, 3), np.uint8)
        colors = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0)]
        for idx, color in enumerate(colors):
            r, c = divmod(idx, 2)
            sheet[r * 100:(r + 1) * 100, c * 160:(c + 1) * 160] = color
        ok, buf = cv2.imencode(".jpg", sheet)
        self.assertTrue(ok)
        tiles = app.slice_storyboard_sheet(buf.tobytes(), 2, 2, start_time=10.0, duration=20.0)
        self.assertEqual([t for t, _ in tiles], [10.0, 15.0, 20.0, 25.0])
        self.assertTrue(all(img.shape == (100, 160, 3) for _, img in tiles))

        info = {
            "formats": [
                {"format_note": "storyboard", "ext": "mhtml", "width": 80, "height": 45,
                 "rows": 5, "columns": 5, "fragments": [{"url": "https://i.ytimg.com/s1", "duration": 10}]},
                {"format_note": "storyboard", "ext": "mhtml", "width": 160, "height": 90,
                 "rows": 5, "columns": 5, "fragments": [{"url": "https://i.ytimg.com/s2", "duration": 10}]},
                {"height": 720, "ext": "webm", "vcodec": "vp9", "protocol": "https",
                 "url": "https://example.com/720.webm", "tbr": 900},
                {"height": 720, "ext": "mp4", "vcodec": "avc1.4d401f", "protocol": "https",
                 "url": "https://example.com/720.mp4", "tbr": 800},
            ]
        }
        sb, stream = app._best_storyboard_and_stream(info)
        self.assertEqual(sb["width"], 160)
        self.assertEqual(stream["ext"], "mp4")

        fallback_info = {
            "formats": [
                {"format_note": "storyboard", "ext": "mhtml", "width": 160, "height": 90,
                 "rows": 5, "columns": 5, "fragments": [{"url": "https://i.ytimg.com/s2", "duration": 10}]},
                {"height": 1080, "ext": "mp4", "vcodec": "avc1.640028", "protocol": "https",
                 "url": "https://example.com/1080.mp4", "tbr": 1500},
                {"height": 360, "ext": "mp4", "vcodec": "avc1.42001E", "protocol": "https",
                 "url": "https://example.com/360.mp4", "tbr": 400},
            ]
        }
        _, fb_stream = app._best_storyboard_and_stream(fallback_info)
        self.assertEqual(fb_stream["height"], 1080)

    def test_upload_with_docx(self):
        from docx import Document

        with tempfile.TemporaryDirectory() as folder:
            video = Path(folder) / "demo.mp4"
            writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"mp4v"), 10, (640, 360))
            for i in range(40):
                frame = np.full((360, 640, 3), 255, np.uint8)
                cv2.putText(frame, "CHAPTER ONE" if i < 20 else "SUMMARY", (50, 160), 0, 2, (0, 0, 0), 4)
                writer.write(frame)
            writer.release()
            options = dict(
                upload=io.BytesIO(video.read_bytes()),
                frame_interval=0.5, filter_faces=False, trim_borders=False,
                enable_perspective=False, ignore_presenter=False, presenter_location="none",
                sensitivity=5, deduplicate=True, pre_change_seconds=0.5,
                extract_ocr=False, export_docx=True, include_video=False, fast_storyboard=False,
            )
            job = dict(lock=threading.Lock(), cancel_event=threading.Event())
            app._process_video_job("upload:docx-test", options, job)
            self.assertEqual(job["status"], "complete", job["message"])
            result = job["result"]
            self.addCleanup(result["exports"].cleanup)
            self.assertIsNotNone(result["docx"])
            self.assertTrue(result["docx"].is_file())
            doc = Document(str(result["docx"]))
            text = "\n".join(p.text for p in doc.paragraphs).upper()
            self.assertIn("CHAPTER", text)
            self.assertIn("SUMMARY", text)

    def test_upload(self):
        with tempfile.TemporaryDirectory() as folder:
            video = Path(folder) / "demo.mp4"
            writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"mp4v"), 10, (640,360))
            for i in range(60):
                frame = np.full((360,640,3),255,np.uint8)
                cv2.putText(frame,"Lesson one" if i<40 else "Summary",(50,100),0,2,(0,0,0),3)
                if 20<=i<40:
                    cv2.putText(frame,"Added bullet",(60,160),0,1,(0,0,0),2)
                writer.write(frame)
            writer.release()
            section = app.extract_frames(str(video), str(Path(folder)/"section"), .5,
                start_seconds=2, duration_seconds=2, cancel_event=threading.Event())
            self.assertEqual([t for t,_ in section],[2,2.5,3,3.5])
            self.assertLess(section[0][1][130:170].mean(),254)
            streamed = app.scan_native(str(video), folder, 2, 2, .5,
                {"filter_faces": False}, {"cancel_event": threading.Event()}, lambda _: None)
            self.assertEqual([t for t,_ in streamed.entries], [2,2.5,3,3.5])
            self.assertEqual(streamed[0][1].shape, (360,640,3))
            self.assertLess(streamed[0][1][130:170].mean(),254)
            options = dict(upload=io.BytesIO(video.read_bytes()),
                frame_interval=.5,filter_faces=True,trim_borders=True,enable_perspective=False,
                ignore_presenter=True,presenter_location="auto",sensitivity=5,deduplicate=False,
                pre_change_seconds=.5,extract_ocr=False)
            job = dict(lock=threading.Lock(),cancel_event=threading.Event())
            app._process_video_job("upload:test",options,job)
            self.assertEqual(job["status"],"complete",job["message"])
            result=job["result"]
            self.assertEqual([r[0] for r in result["slide_texts"]],[1.5,3.5,5.5])
            self.addCleanup(result["exports"].cleanup)
            first,last,ppt,pdf = result["parts"][0]
            self.assertEqual((first,last),(1,3))
            self.assertEqual(len(Presentation(str(ppt)).slides),3)
            self.assertEqual(pdf.read_bytes().count(b"/Type /Page\n"),3)

    def test_motion(self):
        frames = [(i,np.full((100,200,3),50+i*6,np.uint8)) for i in range(24)]
        self.assertEqual([t for t,_ in app.detect_slide_changes(frames)],[0,10,20,23])

    def test_webcam(self):
        frames = [(i,np.full((100,200,3),255,np.uint8)) for i in range(6)]
        for i,frame in frames:
            frame[65:,150:] = i*30
        mask=app.build_presenter_mask(frames,"Bottom-Right")
        self.assertEqual(len(app.detect_slide_changes(frames,presenter_mask=mask)),1)

    def test_adaptive_length(self):
        from unittest.mock import patch
        with patch.object(app,"HOSTED",True), patch.object(app,"MAX_HOURS",6):
            free = 4 * 1024**3
            for hours in (1,2,4,6):
                self.assertEqual(app.plan_scan(hours*3600,0,0,.5,free),(hours*3600,hours/2))
            self.assertEqual(app.plan_scan(36000,21600,28800,.5,free),(7200,1))
            self.assertEqual(app.plan_scan(3600,0,0,.5,app.RESERVE+3600*256*1024),(3600,1))
            for start,end in [(0,0),(36000,0),(300,200)]:
                with self.assertRaises(ValueError):
                    app.plan_scan(36000,start,end,.5,free)

    def test_multipart_no_omissions(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            image = folder / "input.jpg"
            cv2.imwrite(str(image),np.full((64,96,3),190,np.uint8))
            job = dict(lock=threading.Lock(),cancel_event=threading.Event())
            rows, parts = app.export_parts([(i,image) for i in range(213)],folder,False,job)
            self.assertEqual([(a,b) for a,b,_,_ in parts],[(1,100),(101,200),(201,213)])
            self.assertEqual([r[0] for r in rows],list(range(213)))
            stamps = []
            for first,last,ppt,pdf in parts:
                self.assertEqual(ppt.stem,pdf.stem)
                deck = Presentation(str(ppt))
                stamps.extend(s.notes_slide.notes_text_frame.text.strip() for s in deck.slides)
                self.assertEqual(pdf.read_bytes().count(b"/Type /Page\n"),last-first+1)
            self.assertEqual(stamps,[app.format_timestamp(i) for i in range(213)])

    def test_completed_slides(self):
        with tempfile.TemporaryDirectory() as root:
            entries=[]
            for i in range(4):
                img=np.full((360,640,3),255,np.uint8)
                cv2.putText(img,"Lesson one" if i<2 else "Summary",(50,80 if i<2 else 170),0,2,(0,0,0),3)
                if i%2:
                    cv2.putText(img,"Worked answer",(60,270),0,1,(0,0,0),2)
                path=Path(root)/f"{i}.jpg"
                cv2.imwrite(str(path),img)
                entries.append((i,path))
            result=app.completed_slides(app.FrameCollection(entries))
            self.assertEqual(result.entries, [entries[1],entries[3]])
            job=dict(lock=threading.Lock(),cancel_event=threading.Event())
            _,pairs=app.export_parts(entries*26,Path(root),False,job,single=True)
            self.assertEqual(len(pairs),1)
            self.assertEqual(len(Presentation(str(pairs[0][2])).slides),104)

    def test_parallel_comparison_preserves_order_and_scores(self):
        from unittest.mock import patch
        rng=np.random.default_rng(42)
        for width in (638,640):
            a,b=rng.integers(0,256,(2,360,width,3),dtype=np.uint8)
            mask=app.build_presenter_mask([], "Bottom-Right")
            diff=cv2.absdiff(app._small_gray(a),app._small_gray(b))
            diff[mask>0]=0
            self.assertEqual(app.frame_change_score(a,b,mask),
                             cv2.mean(diff)[0]/255+3.5*float(np.mean(diff>18)))
        frames=[(i/2,img) for i,img in enumerate([a]*8+[b]*6+[a]*10+[b]*2)]
        with patch.object(app,"FRAME_WORKERS",4):
            self.assertEqual([t for t,_ in app.detect_slide_changes(frames,pre_change_seconds=.5)],[3.5,6.5])
            with self.assertRaises(app.ProcessingCancelled):
                stop=threading.Event()
                stop.set()
                app.detect_slide_changes(frames,cancel_event=stop)

    def test_video_format_prefers_h264_with_audio(self):
        with_audio = app._video_download_format(True)
        self.assertIn("vcodec^=avc1", with_audio)
        self.assertIn("bestaudio", with_audio)
        self.assertLess(with_audio.index("vcodec^=avc1"), with_audio.index("best[ext=mp4]"))
        video_only = app._video_download_format(False)
        self.assertNotIn("bestaudio", video_only)

    def test_gemini_ocr_and_fallback(self):
        from unittest.mock import MagicMock, patch
        import os

        with tempfile.TemporaryDirectory() as root:
            img = np.full((180, 480, 3), 255, np.uint8)
            cv2.putText(img, "FALLBACK", (30, 110), cv2.FONT_HERSHEY_SIMPLEX, 2.0, (0, 0, 0), 4)
            p = Path(root) / "slide.jpg"
            cv2.imwrite(str(p), img)

            mock_resp = MagicMock()
            mock_resp.json.return_value = {
                "candidates": [{"content": {"parts": [{"text": "ΔABC with ∠A = 60°"}]}}]
            }
            with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}, clear=False):
                with patch.object(app.requests, "post", return_value=mock_resp) as post:
                    texts = app.extract_ocr_parallel([p])
                    self.assertEqual(texts, ["ΔABC with ∠A = 60°"])
                    self.assertEqual(post.call_args.kwargs["headers"]["x-goog-api-key"], "test-key")
                with patch.object(app.requests, "post", side_effect=RuntimeError("boom")):
                    texts = app.extract_ocr_parallel([p])
                    self.assertIn("FALLBACK", texts[0].upper())

    def test_streamlit_only_default_and_secrets_lookup(self):
        from unittest.mock import patch
        import os
        from streamlit.testing.v1 import AppTest

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SLIDENOTES_QUEUE", None)
            with patch.object(app.os, "name", "posix"):
                self.assertEqual(app._config_value("SLIDENOTES_QUEUE", "0"), "0")
            with patch.object(app.st, "secrets", {"GEMINI_API_KEY": "from-secret"}):
                os.environ.pop("GEMINI_API_KEY", None)
                self.assertEqual(app._config_value("GEMINI_API_KEY", ""), "from-secret")
        ui = AppTest.from_file(str(Path(__file__).resolve().parent.parent / "app.py")).run(timeout=30)
        self.assertFalse(ui.exception)
        captions = " ".join(c.value for c in ui.caption)
        self.assertNotIn("Optional queue mode is enabled", captions)
        self.assertNotIn("owner's computer processes", captions)
        browser_links = [b for b in ui.get("link_button") if b.proto.label == "Open Browser Capture"]
        self.assertEqual(len(browser_links), 1)
        self.assertIn("shanu1110.github.io/yt-slide", browser_links[0].proto.url)

    def test_storyboard_draft_fallback_on_403_and_offline_worker(self):
        from unittest.mock import MagicMock, patch
        import slidenotes.remote_jobs as remote_jobs
        import yt_dlp

        img = np.full((180, 320, 3), 255, np.uint8)
        cv2.putText(img, "DRAFT ONE", (20, 100), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 0, 0), 3)
        ok, encoded = cv2.imencode(".jpg", img)
        self.assertTrue(ok)
        fake_draft = (app.FrameCollection([(0.0, encoded.tobytes())]), 60.0, 320, 180)
        opts = dict(
            frame_interval=0.5, pre_change_seconds=0.5, sensitivity=5,
            start_seconds=0, end_seconds=0, filter_faces=False, trim_borders=False,
            enable_perspective=False, deduplicate=True, ignore_presenter=False,
            presenter_location="none", extract_ocr=False, fast_storyboard=True,
            export_docx=True, include_video=True,
        )
        job = dict(lock=threading.Lock(), cancel_event=threading.Event(), status="running", stage="starting", progress=None, message="", result=None, timings={})
        with patch.object(app, "download_video", side_effect=yt_dlp.utils.DownloadError("HTTP Error 403: Forbidden")), \
                patch.object(app, "extract_storyboard_draft", return_value=fake_draft):
            app._process_video_job("https://www.youtube.com/watch?v=-8gXWpRjVY8", opts.copy(), job)
        self.assertEqual(job["status"], "complete", job["message"])
        self.assertIn("320 × 180 storyboard draft", job["message"])
        self.assertTrue(job["result"]["is_fallback"])
        self.assertIn("shanu1110.github.io/yt-slide", job["result"]["browser_url"])
        self.assertIn("video=-8gXWpRjVY8", job["result"]["browser_url"])
        self.assertIsNone(job["result"]["video"])
        self.assertTrue(job["result"]["docx"].is_file())
        self.addCleanup(job["result"]["exports"].cleanup)

        job2 = dict(lock=threading.Lock(), cancel_event=threading.Event(), status="running", stage="starting", progress=None, message="", result=None, timings={})
        offline_resp = MagicMock()
        offline_resp.json.return_value = {"online": False}
        with patch.object(remote_jobs.requests, "get", return_value=offline_resp), \
                patch.object(app, "extract_storyboard_draft", return_value=fake_draft) as draft_fn:
            remote_jobs.remote_job("https://www.youtube.com/watch?v=-8gXWpRjVY8", opts.copy(), job2)
            draft_fn.assert_called_once()
        self.assertEqual(job2["status"], "complete", job2["message"])
        self.assertIn("storyboard draft", job2["message"])
        self.addCleanup(job2["result"]["exports"].cleanup)
