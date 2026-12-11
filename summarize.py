"""새 글 알림에 붙이는 요약 — 본문에서 핵심 줄만 뽑는다(AI·열쇠·비용 없음 · 숫자를 지어내지 않음).

매물 글은 칸(프리미엄·필요 자금·면적 …) 값을, 그 밖의 글은 핵심 문장 3개를 낸다.
블로그 글이 카페 링크뿐이면 공개 카페 글을 대신 읽는다. 못 읽으면 빈 목록(알림은 그대로).
"""

import logging
import re

import requests
from bs4 import BeautifulSoup

import naver_blog

logger = logging.getLogger(__name__)

TIMEOUT = 8
LINES = 3        # 요약 줄 수
WIDTH = 80       # 한 줄 글자 상한
SHORT_BODY = 60  # 이보다 짧으면 본문이 없는 것으로 본다

# 매물 칸 이름 → 요약에 쓸 이름
LABELS = {
    "매매가": "매매가", "프리미엄": "프리미엄", "권리가액": "권리가", "감정평가액": "감정가",
    "현재 필요한 자금": "필요 자금", "초기투자금": "초기투자금", "전세": "전세",
    "보증금": "보증금", "주거면적": "면적", "전용면적": "면적",
}
SKIP = re.compile(r"https?://|출처|연락처|공인중개사|등록번호|01[016789][-. ]?\d{3,4}|^[#\W_]+$")
NUMBER = re.compile(r"\d[\d,.]*\s*(억|만|천|%|원|일|월|년|세대|가구|동|층|평)")


def _clean(text):
    return " ".join(text.replace("​", " ").split())


def _cut(text):
    return text if len(text) <= WIDTH else text[: WIDTH - 1].rstrip() + "…"


def paragraphs(html_text):
    soup = BeautifulSoup(html_text, "html.parser")
    nodes = soup.select(".se-main-container p.se-text-paragraph") or soup.select("p.se-text-paragraph")
    if nodes:
        lines = [n.get_text("") for n in nodes]
    else:
        box = soup.select_one("#postViewArea") or soup
        lines = box.get_text("\n").split("\n")
    return [x for x in (_clean(line) for line in lines) if x]


def _get(url):
    r = requests.get(url, headers={"User-Agent": naver_blog.USER_AGENT, "Referer": url}, timeout=TIMEOUT)
    r.raise_for_status()
    return r


def _thin(lines, title):
    rest = [x for x in lines if x != title and not SKIP.search(x)]
    return len(" ".join(rest)) < SHORT_BODY


def fetch_lines(link, title):
    blog_id = naver_blog.extract_blog_id(link)
    number = re.search(r"/(\d{8,})", link)
    if not blog_id or not number:
        return []
    lines = paragraphs(_get(f"https://m.blog.naver.com/PostView.naver?blogId={blog_id}&logNo={number.group(1)}").text)
    if _thin(lines, title):
        cafe = re.search(r"cafe\.naver\.com/([\w-]+)/(\d+)", " ".join(lines))
        if cafe:
            data = _get("https://apis.naver.com/cafe-web/cafe-articleapi/v2.1/cafes/"
                        f"{cafe.group(1)}/articles/{cafe.group(2)}?useCafeId=false").json()
            lines = paragraphs(data["result"]["article"]["contentHtml"])
    return lines


def listings(lines):
    """칸 이름 다음 줄이 값인 매물 글 → 매물마다 한 줄. 매물 글이 아니면 빈 목록."""
    found, item = [], {}
    for label, value in zip(lines, lines[1:]):
        name = LABELS.get(label.rstrip(" :"))
        money = r"\d" if name == "면적" else r"\d\s*(억|천|만|원)"
        if not name or not re.search(money, value) or len(value) > 30:
            continue
        if name in item:
            found.append(item)
            item = {}
        item[name] = value
    if item:
        found.append(item)
    if not any(k in x for x in found for k in ("매매가", "프리미엄", "전세", "필요 자금")):
        return []
    return [_cut(" · ".join(f"{k} {v}" for k, v in x.items())) for x in found[:LINES]]


def key_sentences(lines, title):
    text = " ".join(x for x in lines if x != title and not SKIP.search(x))
    parts = []
    for part in re.split(r"(?<=[.!?])(?<!\d\.)\s+(?=\D)|(?<=[다요]\.)", text):
        part = part.strip(" |-=*")
        while len(part) > WIDTH * 2:  # 마침표 없이 이어 쓴 글은 길이로 끊는다
            at = part.rfind(" ", 0, WIDTH)
            at = at if at > 0 else WIDTH
            parts.append(part[:at])
            part = part[at:].strip()
        if len(part) >= 12:
            parts.append(part)
    words = [w for w in re.findall(r"[가-힣A-Za-z0-9]{2,}", title)]

    def score(i):
        part = parts[i]
        return (2 * sum(w in part for w in words) + (2 if NUMBER.search(part) else 0)
                + (3 - i if i < 3 else 0) - (2 if len(part) > WIDTH * 1.5 else 0))

    best = sorted(sorted(range(len(parts)), key=lambda i: (-score(i), i))[:LINES])
    return [_cut(parts[i]) for i in best]


def summarize(link, title):
    try:
        lines = fetch_lines(link, title)
        if _thin(lines, title):
            return []
        return listings(lines) or key_sentences(lines, title)
    except Exception as e:
        logger.warning("summary failed %s: %s", link, e)
        return []


def message(blog_name, title, link):
    head = f"🔔 [{blog_name}] 새 글 등록\n{title}"
    lines = summarize(link, title)
    if not lines:
        return f"{head}\n{link}"
    return head + "\n\n📌 요약\n" + "\n".join(f"· {x}" for x in lines) + f"\n\n{link}"
