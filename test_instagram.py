import unittest
import io
import json
from PIL import Image
from pptx import Presentation
from instagram_post import post_code, photo_urls, photo_exports, fetch


class InstagramTests(unittest.TestCase):
    def test_urls(self):
        self.assertEqual(post_code("https://www.instagram.com/p/ABC123_/?img_index=4"),"ABC123_")
        self.assertEqual(post_code("https://instagram.com/name/p/ABCDE/"),"ABCDE")
        for url in ("https://instagram.com.example.org/p/ABC123/", "https://instagram.com/reel/ABC123/", "https://localhost/p/ABC123/"):
            with self.assertRaises(ValueError):
                post_code(url)
        with self.assertRaises(ValueError):
            fetch("https://example.org/photo.jpg",1024,True)

    def test_mixed(self):
        children = [{"node":{"display_url":url,"is_video":video}} for url,video in
                    [("a",False),("b",True),("c",False),("a",False)]]
        media = {"shortcode":"ABC123", "edge_sidecar_to_children":{"edges":children}}
        def embed():
            return json.dumps({"contextJSON":json.dumps({"gql_data":{"shortcode_media":media}})})
        self.assertEqual(photo_urls(embed(),"ABC123"),(["a","c","a"],1))
        media["edge_sidecar_to_children"]["count"]=6
        with self.assertRaises(ValueError):
            photo_urls(embed(),"ABC123")

    def test_single(self):
        html = '{"isSidecar":false,"isRichEmbed":false}<img class="EmbeddedMediaImage" src="one">'
        self.assertEqual(photo_urls(html,"ABC123"),(["one"],0))
        with self.assertRaises(ValueError):
            photo_urls(html.replace('Sidecar":false','Sidecar":true'),"ABC123")

    def test_order_and_sizes(self):
        photos=[]
        for w,h in [(320,500),(450,300),(400,400)]:
            buf=io.BytesIO()
            Image.new("RGB",(w,h),"red").save(buf,"JPEG")
            photos.append(buf.getvalue())
        pdf,ppt=photo_exports(photos)
        self.assertEqual(pdf.count(b"/Type /Page\n"),3)
        deck=Presentation(io.BytesIO(ppt))
        self.assertEqual([s.shapes[0].image.blob for s in deck.slides],photos)
        for slide in deck.slides:
            pic=slide.shapes[0]
            self.assertLessEqual(pic.left+pic.width,deck.slide_width)
            self.assertLessEqual(pic.top+pic.height,deck.slide_height)
