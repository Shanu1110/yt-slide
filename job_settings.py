import re

BASE = "https://shanu-slidenotes.onrender.com"


def validated(data):
    if type(data) is not dict or not re.fullmatch(r"[a-zA-Z0-9_-]{11}",data["video"]):
        raise ValueError()
    result = {"video":data["video"]}
    for name in ("filter_faces","trim_borders","enable_perspective","deduplicate","ignore_presenter","extract_ocr"):
        if type(data[name]) is not bool:
            raise ValueError()
        result[name] = data[name]
    for name, allowed in {"frame_interval":(.5,1,2), "pre_change_seconds":(.5,1,2), "sensitivity":range(1,6)}.items():
        if type(data[name]) not in (int,float) or data[name] not in allowed:
            raise ValueError()
        result[name] = data[name]
    for name in ("start_seconds","end_seconds"):
        if type(data[name]) is not int or not 0<=data[name]<=86400:
            raise ValueError()
        result[name]=data[name]
    value=data["presenter_location"]
    if type(value) is not str or len(value)>80:
        raise ValueError()
    result["presenter_location"]=value
    for name in ("fast_storyboard","export_docx","include_video"):
        if name in data:
            if type(data[name]) is not bool:
                raise ValueError()
            result[name] = data[name]
    return result
