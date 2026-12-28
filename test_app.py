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
            options = dict(upload=io.BytesIO(video.read_bytes()),max_duration_seconds=3600,
                frame_interval=.5,filter_faces=True,trim_borders=True,enable_perspective=False,
                ignore_presenter=True,presenter_location="auto",sensitivity=5,deduplicate=True,
                pre_change_seconds=.5,extract_ocr=False)
            job = dict(lock=threading.Lock(),cancel_event=threading.Event())
            app._process_video_job("upload:test",options,job)
            self.assertEqual(job["status"],"complete",job["message"])
            result=job["result"]
            self.assertEqual([r[0] for r in result["slide_texts"]],[1.5,3.5,5.5])
            self.assertEqual(len(Presentation(io.BytesIO(result["presentation_bytes"])).slides),3)
            self.assertEqual(result["pdf_bytes"].count(b"/Type /Page\n"),3)

    def test_motion(self):
        frames = [(i,np.full((100,200,3),50+i*6,np.uint8)) for i in range(24)]
        self.assertEqual([t for t,_ in app.detect_slide_changes(frames)],[0,10,20,23])

    def test_webcam(self):
        frames = [(i,np.full((100,200,3),255,np.uint8)) for i in range(6)]
        for i,frame in frames:
            frame[65:,150:] = i*30
        mask=app.build_presenter_mask(frames,"Bottom-Right")
        self.assertEqual(len(app.detect_slide_changes(frames,presenter_mask=mask)),1)
