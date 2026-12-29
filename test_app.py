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

        ui = AppTest.from_file(str(Path(__file__).with_name("app.py"))).run(timeout=30)
        self.assertFalse(ui.exception)
        self.assertEqual(ui.radio(key="sources").value, "YouTube")
        self.assertEqual(ui.radio(key="modes").value, "Unique slides")
        trim = next(c for c in ui.checkbox if c.label == "Trim black letterbox borders")
        self.assertFalse(trim.value)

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
