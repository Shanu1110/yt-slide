"""Convert public Instagram photo embeds without accounts or cookies."""
import io
import json
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

import requests
from PIL import Image, ImageOps
from pptx import Presentation
from pptx.util import Inches
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas


def post_code(value):
    u = urlsplit(value.strip())
    match = re.fullmatch(r"/(?:[a-zA-Z0-9_.]+/)?p/([A-Za-z0-9_-]{5,20})/?", u.path)
    if u.scheme != "https" or u.netloc.lower() not in {
        "instagram.com", "www.instagram.com", "m.instagram.com"
    } or not match:
        raise ValueError("Paste an Instagram post link such as https://www.instagram.com/p/ABC123/.")
    return match[1]


class PhotoParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.images = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "img" and "EmbeddedMediaImage" in (attrs.get("class") or "").split():
            self.images.append(attrs.get("src"))


def photo_urls(html, code):
    for match in re.finditer(r'"contextJSON"\s*:\s*(?=")', html):
        raw, _ = json.JSONDecoder().raw_decode(html, match.end())
        data = json.loads(raw)
        media = (data.get("gql_data") or {}).get("shortcode_media") or {}
        if media.get("shortcode") != code:
            continue
        if (data.get("context") or {}).get("copyright_blocked"):
            break
        sidecar = media.get("edge_sidecar_to_children")
        if sidecar is not None:
            nodes = [edge["node"] for edge in sidecar["edges"]]
            if not nodes or len(nodes) != sidecar.get("count", len(nodes)):
                break
        elif media.get("__typename") == "GraphImage":
            nodes = [media]
        else:
            break
        photos = []
        for item in nodes:
            if item["is_video"]:
                continue
            choices = item.get("display_resources") or []
            url = item.get("display_url")
            if choices:
                url = max(choices, key=lambda x:x.get("config_width", 0)).get("src") or url
            if not url:
                raise ValueError("A photo is missing from the post. No partial file was created.")
            photos.append(url)
        if not photos:
            raise ValueError("This post contains only videos. Choose a post with photos.")
        return photos, len(nodes)-len(photos)
    if '"isSidecar":false' in html and '"isRichEmbed":false' in html:
        parser = PhotoParser()
        parser.feed(html)
        if len(parser.images) == 1 and parser.images[0]:
            return parser.images, 0
    raise ValueError("Instagram did not share the full post. Use a public photo post with embedding enabled.")


def fetch(url, limit, image=False):
    if image:
        u = urlsplit(url)
        if (u.scheme != "https" or u.username is not None or u.port not in (None,443)
                or not (u.hostname or "").endswith((".cdninstagram.com", ".fbcdn.net"))):
            raise ValueError("Instagram supplied an unsupported image location.")
    with requests.get(url, timeout=(6, 15), stream=True, allow_redirects=False) as response:
        if response.status_code != 200:
            raise ValueError("Instagram did not allow access to this post. Try a public post later.")
        content = bytearray()
        for chunk in response.iter_content(65536):
            if len(content) + len(chunk) > limit:
                raise ValueError("This post exceeds the photo size limit.")
            content.extend(chunk)
        return bytes(content)


def read_post(code, progress):
    if not re.fullmatch(r"[A-Za-z0-9_-]{5,20}", code):
        raise ValueError("Invalid Instagram post ID.")
    html = fetch(f"https://www.instagram.com/p/{code}/embed/captioned/", 4*1024**2)
    links, skipped = photo_urls(html.decode("utf-8"), code)
    if len(links)>20:
        raise ValueError("This post exceeds the 20-photo limit.")
    images = []
    remaining = 60*1024**2
    for i, url in enumerate(links):
        progress(i, len(links))
        raw = fetch(url, min(remaining, 12*1024**2), image=True)
        with Image.open(io.BytesIO(raw)) as image:
            if image.width*image.height > 20000000 or image.format not in ("JPEG","PNG","WEBP"):
                raise ValueError("Unsupported photo size or format.")
            if image.format == "JPEG" and image.getexif().get(274,1) == 1:
                image.load()
            else:
                stream = io.BytesIO()
                ImageOps.exif_transpose(image).convert("RGB").save(stream,"JPEG",quality=95)
                raw = stream.getvalue()
        remaining -= len(raw)
        if remaining < 0:
            raise ValueError("This post exceeds the photo size limit.")
        images.append(raw)
    return images, skipped


def photo_exports(images):
    """Give each PDF page its own aspect ratio. Fit mixed sizes onto a shared deck."""
    sizes = []
    for raw in images:
        with Image.open(io.BytesIO(raw)) as im:
            sizes.append(im.size)
    ratio = sorted(w/h for w,h in sizes)[len(images)//2]
    deck = Presentation()
    deck.slide_width = Inches(10*min(1,ratio))
    deck.slide_height = Inches(10*min(1,1/ratio))
    output = io.BytesIO()
    pdf = Canvas(output)
    for raw, (w,h) in zip(images,sizes):
        factor = 792/max(w,h)
        pdf.setPageSize((w*factor,h*factor))
        pdf.drawImage(ImageReader(io.BytesIO(raw)),0,0,w*factor,h*factor)
        pdf.showPage()
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        scale = min(deck.slide_width/w,deck.slide_height/h)
        width,height = round(w*scale),round(h*scale)
        slide.shapes.add_picture(io.BytesIO(raw),(deck.slide_width-width)//2,
                                 (deck.slide_height-height)//2,width,height)
    pdf.save()
    ppt = io.BytesIO()
    deck.save(ppt)
    return output.getvalue(),ppt.getvalue()


def render_instagram(st):
    link = st.text_input("Instagram post link",placeholder="https://www.instagram.com/p/…").strip()
    st.caption("Public photo posts only. All photos stay in order, one per page or slide. Videos are skipped. Only use posts you have permission to save.")
    if not link:
        st.button("Create PDF and PowerPoint", disabled=True, width="stretch")
        return
    try:
        code = post_code(link)
    except ValueError as exc:
        st.warning(str(exc))
        return
    if st.button("Create PDF and PowerPoint",type="primary",width="stretch"):
        st.session_state.pop("ig_result",None)
        bar = st.progress(0,text="Reading the public post…")
        try:
            def progress(i,total):
                bar.progress(i/(total+1),text=f"Reading photo {i+1} of {total}")
            images, skipped = read_post(code,progress)
            bar.progress(.95,text="Creating both files…")
            pdf,ppt = photo_exports(images)
            st.session_state.ig_result = code,len(images),skipped,pdf,ppt
        except (json.JSONDecodeError,KeyError,TypeError,requests.RequestException,OSError,Image.DecompressionBombError):
            st.error("Instagram did not return all the photos. No partial files were created.")
        except ValueError as exc:
            st.error(str(exc))
        finally:
            bar.empty()
    result = st.session_state.get("ig_result")
    if result and result[0]==code:
        _,count,skipped,pdf,ppt = result
        st.success(f"{count} photo{'s' if count!=1 else ''} · 1 PDF · 1 PowerPoint")
        if skipped:
            st.caption(f"Video items skipped: {skipped}")
        a,b=st.columns(2)
        a.download_button("Download PDF",pdf,f"Instagram-{code}.pdf","application/pdf",on_click="ignore",width="stretch")
        b.download_button("Download PowerPoint",ppt,f"Instagram-{code}.pptx",
                          "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                          on_click="ignore",width="stretch")
        if st.button("Clear photo downloads"):
            del st.session_state.ig_result
            st.rerun()
