"""서울시보 🔴 고시의 본문 쪽을 그림으로 잘라 텔레그램 앨범으로 보낸다.

파라님 12/3 「시보에서 레드버튼 붙는 부분은 그 해당 부분만 발췌해서 텔로 같이 줘. 이미지로 주면 됨.」
· 목차의 고시 번호(제2026-696호)로 본문 머리(◈ 서울특별시고시 제…호)를 찾고, 다음 ◈ 머리 앞까지 쪽마다 잘라 JPEG
· 첫 쪽은 머리 위를, 끝 쪽은 다음 고시 머리 아래를 잘라 냄 · 쪽 상한 30(앨범 10장씩)
"""
import io
import json
import logging
import time

import requests

logger = logging.getLogger(__name__)

MAX_PAGES = 30
DPI = 125


def _is_toc(page):
    return page.get_text().count("· ·") > 5


def notice_images(pdf_bytes, num, max_pages=MAX_PAGES, dpi=DPI):
    """고시 번호 num(예 "2026-696") 본문을 쪽별 JPEG 바이트 목록으로. 못 찾으면 []."""
    import pymupdf

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    key = "제%s호" % num
    start = None
    for p in range(1, len(doc)):
        page = doc[p]
        hits = page.search_for(key)
        if not hits or _is_toc(page):
            continue
        marks = page.search_for("◈")
        for h in hits:
            if any(abs(m.y0 - h.y0) < 8 for m in marks):
                start = (p, min(m.y0 for m in marks if abs(m.y0 - h.y0) < 8))
                break
        if start:
            break
    if not start:
        return []
    out = []
    p = start[0]
    while p < len(doc) and len(out) < max_pages:
        page = doc[p]
        w, h = page.rect.width, page.rect.height
        top = start[1] - 10 if p == start[0] else 0
        nxt = [m.y0 for m in page.search_for("◈") if m.y0 > top + 20]
        bottom = min(nxt) - 6 if nxt else h
        clip = pymupdf.Rect(0, top, w, bottom)
        # 끝 쪽 위 조각이 쪽 머리(서울시보 제…호 · 날짜)와 「공 고」 갈래 글뿐이면 버림
        body = page.get_text(clip=pymupdf.Rect(0, max(top, 75), w, bottom)).replace(" ", "").replace("\n", "")
        if bottom - top > 40 and (p == start[0] or len(body) > 12):
            out.append(page.get_pixmap(dpi=dpi, clip=clip).tobytes("jpeg"))
        if nxt:
            break
        p += 1
    return out


def send_album(token, chat_id, images, caption):
    """사진 묶음을 10장씩 앨범으로. 첫 장에 글(1,024자 안)."""
    for k in range(0, len(images), 10):
        part = images[k:k + 10]
        media, files = [], {}
        for i, b in enumerate(part):
            name = "p%d" % i
            files[name] = (name + ".jpg", io.BytesIO(b), "image/jpeg")
            m = {"type": "photo", "media": "attach://" + name}
            if k == 0 and i == 0 and caption:
                m["caption"] = caption[:1000]
            media.append(m)
        for attempt in range(3):
            if len(part) == 1:
                f = files["p0"]
                r = requests.post("https://api.telegram.org/bot%s/sendPhoto" % token,
                                  data={"chat_id": chat_id, "caption": media[0].get("caption", "")},
                                  files={"photo": f}, timeout=120)
            else:
                r = requests.post("https://api.telegram.org/bot%s/sendMediaGroup" % token,
                                  data={"chat_id": chat_id, "media": json.dumps(media, ensure_ascii=False)},
                                  files=files, timeout=120)
            if r.status_code >= 500:   # 텔레그램 일시 오류(502) — 잠깐 쉬고 다시
                time.sleep(10)
                for f in files.values():
                    f[1].seek(0)
                continue
            if r.status_code == 429:
                try:
                    time.sleep(r.json()["parameters"]["retry_after"] + 1)
                except Exception:
                    time.sleep(6)
                for f in files.values():
                    f[1].seek(0)
                continue
            if not r.ok:   # 주소에 봇 열쇠가 들어 있어 raise_for_status 대신 상태만
                raise RuntimeError("텔레그램 %s: %s" % (r.status_code, r.text[:200]))
            break
        else:
            raise RuntimeError("텔레그램 %s (3번 실패)" % r.status_code)
        time.sleep(3)
