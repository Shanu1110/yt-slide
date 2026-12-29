"""Shared presentation for the Streamlit export tools."""
from pathlib import Path
import streamlit as st
from base64 import b64encode


def artwork(name, css):
    data = b64encode((Path(__file__).resolve().parent.parent / "assets" / name).read_bytes()).decode()
    return f'<img alt="" class="{css}" src="data:image/svg+xml;base64,{data}">'


def header():
    with st.container(horizontal=True, vertical_alignment="center", key="masthead", wrap=False):
        st.html(f"""<div class="wordmark">{artwork("logo.svg", "logo")}SlideNotes</div>""")
        with st.popover("How it works", icon=":material/help_outline:", type="tertiary"):
            st.markdown("**1. Choose a source**")
            st.write("Paste a public YouTube link, enter Instagram posts in order, or upload an MP4.")
            st.markdown("**2. Pick your level of detail**")
            st.write("Unique slides keeps completed views. Every step includes intermediate writing and animation. Instagram photos stay in post order.")
            st.markdown("**3. Save both files**")
            st.write("Keep this tab open while processing. Download the PDF for reading and the PowerPoint for presenting. Slides contain images.")
            st.caption("YouTube links are processed one at a time on the site owner’s computer. Anyone with the download link can use it for up to an hour. Only process content you have permission to save.")
    st.html(f"""<div class="intro">
<div class="copy"><h1>Turn lessons into<br><em>study notes.</em></h1>
<p>Save videos and photo posts as a PDF and PowerPoint.</p></div>
{artwork("notes.svg", "art")}</div>""")


def sources():
    return st.radio("Source", ["YouTube", "Instagram", "Upload MP4"], horizontal=True,
                    label_visibility="collapsed", key="sources")


def footer():
    st.html('<div class="foot">Only use content you have permission to save.</div>')
