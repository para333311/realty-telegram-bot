"""GitHub Actions 등에서 주기적으로 1회 실행되는 구청 게시판 새 공고 확인 스크립트.

boards.txt에 적힌 게시판들을 확인해서, 처음 보는 공고(키워드 일치)가 있으면
텔레그램으로 알림을 보낸다. 확인한 공고는 seen_boards.json에 저장한다.

boards.txt 형식 (| 로 구분, 키워드는 쉼표로 여러 개, 비우면 전체):
    이름 | 게시판주소 | 키워드1,키워드2 | 부서1,부서2 | 묶음
    5번째 칸 `묶음`: 새 글을 건마다 보내지 않고 모아 두었다가 하루 한 통(DIGEST_HOUR 시 뒤 첫 바퀴)

필요한 환경변수:
- TELEGRAM_BOT_TOKEN: BotFather에서 발급받은 봇 토큰
- TELEGRAM_CHAT_ID: 알림을 받을 채팅 ID
"""

import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

import keywords as keyword_presets
from check_once import send_message, title_matches

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

# 맥(국내 IP) 판은 같은 코드를 다른 목록·기록으로 돌린다 — paracano tools/재재보드-국내.py(11/30)
BOARDS_FILE = os.environ.get("BOARDS_FILE", "boards.txt")
SEEN_FILE = os.environ.get("SEEN_FILE", "seen_boards.json")
SEEN_KEEP = 300  # 게시판별로 보관할 확인한 공고 수
FETCH_WORKERS = 5
FETCH_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 5
KST = timezone(timedelta(hours=9))
DIGEST_HOUR = 18   # 묶음 게시판은 이 시각(KST) 뒤 첫 바퀴에 하루 한 통
DIGEST_MAX = 15    # 한 통에 담는 글 수(텔레그램 글 길이 한도 안)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)


def load_boards():
    if not os.path.exists(BOARDS_FILE):
        return []
    boards = []
    with open(BOARDS_FILE, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split("|")]
            if len(parts) < 2 or not parts[1].startswith("http"):
                logger.warning("boards.txt 형식 오류로 건너뜀: %s", line)
                continue
            keywords = []
            if len(parts) >= 3 and parts[2]:
                # `@표준` 등 프리셋을 실제 키워드 목록으로 펼친다(keywords.py).
                keywords, unknown = keyword_presets.resolve(parts[2].split(","))
                if unknown:
                    logger.warning(
                        "%s: 알 수 없는 키워드 프리셋 무시 %s (사용 가능: %s)",
                        parts[0], unknown, ", ".join(keyword_presets.PRESETS),
                    )
            # 4번째 칸: 부서 필터 (제목이 아니라 글 행 전체 텍스트에서 찾음)
            row_keywords = []
            if len(parts) >= 4 and parts[3]:
                row_keywords = [k.strip() for k in parts[3].split(",") if k.strip()]
            # 5번째 칸 `묶음`: 흐름 파악용(정책 보도자료 등) — 하루 한 통으로 모아 보낸다(11/30)
            digest = len(parts) >= 5 and parts[4] == "묶음"
            boards.append({
                "name": parts[0], "url": parts[1],
                "keywords": keywords, "row_keywords": row_keywords, "digest": digest,
            })
    return boards


TITLE_KEYS = ("TITLE", "POST_TITLE", "SJ", "NTT_SJ", "SUBJECT", "DOC_NM", "NEWS_TITLE", "TIT")
DATE_RE = re.compile(r"\d{4}[-./]\d{1,2}[-./]\d{1,2}")
# 한 글 행에서 여러 날짜(공고일·게시기간 종료일 등)를 모두 뽑기 위한 패턴(2자리 연도도 허용)
DATE_ALL_RE = re.compile(r"\d{2,4}[-./]\d{1,2}[-./]\d{1,2}")


def _parse_date(s):
    parts = re.split(r"[-./]", s)
    if len(parts) != 3:
        return None
    try:
        y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError:
        return None
    if y < 100:
        y += 2000
    try:
        return date(y, m, d)
    except ValueError:
        return None


def pick_posting_date(candidates):
    """게시판 한 행에서 찾은 날짜 후보들 중 실제 '공고일'을 고른다.

    고시공고 목록은 공고일과 함께 게시기간 종료일(마감일, 미래 날짜)을 같이 보여주는
    경우가 많다. 스크래퍼가 실행마다 다른 칸을 잡으면 알림 날짜가 틀리거나(예: 8월로 표시)
    같은 글이 날짜별로 중복 알림되므로, 미래 날짜(마감일)는 배제하고 오늘까지의 날짜 중
    가장 최근(공고일)을 택한다. 판단이 불가하면 첫 후보를 그대로 쓴다.
    """
    if not candidates:
        return ""
    today = date.today()
    limit = today + timedelta(days=1)  # 러너(UTC)/게시판(KST) 시차 흡수용 하루 여유
    parsed = [(d, raw) for raw in candidates if (d := _parse_date(raw))]
    if not parsed:
        return candidates[0]
    past = [(d, raw) for d, raw in parsed if d <= limit]
    if past:
        return max(past, key=lambda p: p[0])[1]  # 오늘까지 중 가장 최근 = 공고일
    return min(parsed, key=lambda p: p[0])[1]     # 전부 미래면 가장 이른 날짜

# 서울 자치구 법정동 코드 앞 5자리 → 구 이름
SEOUL_GU_CODE = {
    "11110": "종로구", "11140": "중구", "11170": "용산구", "11200": "성동구",
    "11215": "광진구", "11230": "동대문구", "11260": "중랑구", "11290": "성북구",
    "11305": "강북구", "11320": "도봉구", "11350": "노원구", "11380": "은평구",
    "11410": "서대문구", "11440": "마포구", "11470": "양천구", "11500": "강서구",
    "11530": "구로구", "11545": "금천구", "11560": "영등포구", "11590": "동작구",
    "11620": "관악구", "11650": "서초구", "11680": "강남구", "11710": "송파구",
    "11740": "강동구",
}


def scrape_seoul_api(url, keywords, row_keywords=(), name=""):
    """서울 열린데이터광장 OpenAPI(JSON)에서 글 목록을 추출한다.

    boards.txt의 주소에 {KEY} 자리에는 SEOUL_API_KEY 환경변수 값이 들어간다.
    """
    key = os.environ.get("SEOUL_API_KEY", "").strip()
    if not key:
        key = "sample"  # 발급 전 테스트용 (5건 제한)
        logger.warning("SEOUL_API_KEY 미설정: sample 키로 호출합니다 (%s)", name or url)
    response = requests.get(url.replace("{KEY}", key), timeout=(15, 40))
    response.raise_for_status()
    data = json.loads(response.text)

    # 응답에서 row 목록 찾기: {서비스명: {list_total_count, RESULT, row: [...]}}
    rows = []
    for value in data.values():
        if isinstance(value, dict) and isinstance(value.get("row"), list):
            rows = value["row"]
            break
    if not rows:
        result = data.get("RESULT") or next(
            (v.get("RESULT") for v in data.values() if isinstance(v, dict)), None
        )
        raise RuntimeError(f"API 응답에 row 없음: {result}")

    posts = []
    for row in rows:
        values = {k: str(v).strip() for k, v in row.items() if v is not None}
        title = next((values[k] for k in TITLE_KEYS if values.get(k)), "")
        if not title:  # 제목 칸을 못 찾으면 가장 긴 문자열을 제목으로
            texts = [v for v in values.values()
                     if v and not v.startswith("http") and not DATE_RE.fullmatch(v)]
            title = max(texts, key=len, default="")
        if len(title) < 3:
            continue

        title_hit = bool(keywords) and title_matches(title, keywords)
        row_hit = False
        if row_keywords:
            # 본문 필드는 제외하고 부서명 등 메타 필드에서만 찾는다 (본문 언급 오탐 방지)
            row_text = " ".join(
                v for k, v in values.items()
                if not any(x in k.upper() for x in ("CONTENT", "EXCERPT", "DESC"))
            )
            row_hit = any(k in row_text for k in row_keywords)
        # 두 필터가 모두 지정되면 OR: 제목 키워드 또는 부서 중 하나만 맞으면 통과
        # (서울시보도자료: 담당 5개 부서 글은 전부 + 타부서라도 재개발 키워드면 수신).
        # 하나만 지정되면 그 필터만 적용한다.
        if keywords and row_keywords:
            if not (title_hit or row_hit):
                continue
        elif keywords and not title_hit:
            continue
        elif row_keywords and not row_hit:
            continue

        link = next((v for v in values.values() if v.startswith("http")), "")
        if not link and values.get("POST_ID"):
            # 서울시 보도자료(SeoulNewsList)는 링크 필드가 없어 직접 구성
            link = f"https://mediahub.seoul.go.kr/archives/{values['POST_ID']}"
        date_val = next((m.group() for v in values.values()
                         for m in [DATE_RE.search(v)] if m), "")
        posts.append({"title": title, "link": link, "date": date_val})

    logger.info("%s: API 행 %d개, 필터 통과 %d건", name or url, len(rows), len(posts))
    return posts


def scrape_urban(url, keywords, row_keywords=(), name=""):
    """서울도시공간포털(urban.seoul.go.kr)의 JSON 목록을 읽는다.

    주소의 쿼리스트링(searchGubun 등)은 POST 본문으로 변환되어 전송된다.
    """
    from urllib.parse import parse_qsl, urlparse

    parsed = urlparse(url)
    body = {"pageNo": 1, "pageSize": 15}
    for k, v in parse_qsl(parsed.query):
        body[k] = int(v) if v.isdigit() else v
    endpoint = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

    response = requests.post(
        endpoint,
        json=body,
        headers={"User-Agent": USER_AGENT,
                 "Referer": "https://urban.seoul.go.kr/view/html/PMNU4010100001"},
        timeout=(15, 40),
    )
    response.raise_for_status()
    rows = response.json().get("content") or []

    posts = []
    for row in rows:
        values = {k: str(v).strip() for k, v in row.items()
                  if isinstance(v, (str, int, float)) and str(v).strip()}
        title = values.get("title") or values.get("subject") or ""
        if len(title) < 3:
            continue

        # 구 이름 추출
        # - 결정고시(ntfc): subject "노원구 | 2026-55" 또는 site "노원구청 도시관리과"
        # - 열람공고(wrtanc): readingArea/announceCode 앞 5자리(구 코드)로 판별
        gu = ""
        subj = values.get("subject", "")
        if "|" in subj:
            gu = subj.split("|", 1)[0].strip()
        if not gu.endswith("구"):
            for code_field in ("readingArea", "announceCode", "siteCode"):
                code = values.get(code_field, "")[:5]
                if code in SEOUL_GU_CODE:
                    gu = SEOUL_GU_CODE[code]
                    break
        if not gu:
            gu = values.get("site", "")

        if keywords and not title_matches(title, keywords):
            continue
        # row_keywords: 구 이름 목록이면 구(gu)로, 그 외(부서명 등)는 메타 필드로 매칭
        if row_keywords:
            if all(k.endswith("구") for k in row_keywords):
                if not any(k in gu for k in row_keywords):
                    continue
            else:
                row_text = " ".join(
                    v for k, v in values.items()
                    if not any(x in k.upper() for x in ("CONTENT", "CONTTXT"))
                )
                if not any(k in row_text for k in row_keywords):
                    continue

        if values.get("announceCode"):  # 열람공고 상세
            link = ("https://urban.seoul.go.kr/view/html/PMNU4010200001"
                    f"?announceCode={values['announceCode']}")
        else:  # 결정고시 등은 목록 페이지로 안내
            link = "https://urban.seoul.go.kr/view/html/PMNU4030100001"

        date_val = ""
        for key in ("announceDate", "noticeDate", "createDatetime"):
            m = DATE_RE.search(values.get(key, ""))
            if m:
                date_val = m.group()
                break

        # 같은 제목이 여러 구에 있을 수 있어 구 이름을 앞에 붙여 구분/중복방지
        display = f"[{gu}] {title}" if gu and gu not in title else title
        posts.append({"title": display, "link": link, "date": date_val})

    logger.info("%s: urban 행 %d개, 필터 통과 %d건", name or url, len(rows), len(posts))
    return posts


def scrape_commission(url, keywords, row_keywords=(), name=""):
    """서울시 도시건축위원회(commission.eseoul.go.kr) 일정·결과 목록을 읽는다.

    각 회의는 <li>(a.CmitList) 안에 회차·위원회명(.col-left)과
    개최일시(.col-right dd)·장소(.place dd)가 담겨 있다.
    """
    response = requests.get(
        url,
        headers={"User-Agent": USER_AGENT,
                 "Referer": "https://commission.eseoul.go.kr/mainInitPlatForm.do"},
        timeout=(15, 40),
    )
    response.encoding = "utf-8"
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")

    rows = soup.select("a.CmitList") or soup.select("ul.schdul-list li, .drop-box")
    posts = []
    for row in rows:
        left = row.select_one(".col-left")
        title = left.get_text(" ", strip=True) if left else ""
        title = re.sub(r"^\d+\s+", "", title).strip()  # 앞 번호 제거
        if len(title) < 5:
            continue

        date_val = ""
        right = row.select_one(".col-right")
        if right:
            dd = right.select_one("dd")
            if dd:
                m = DATE_RE.search(dd.get_text(strip=True))
                date_val = m.group() if m else dd.get_text(strip=True)
        if not date_val:
            m = DATE_RE.search(row.get_text(" ", strip=True))
            date_val = m.group() if m else ""

        place_el = row.select_one(".place dd")
        place = place_el.get_text(" ", strip=True) if place_el else ""

        if keywords and not title_matches(title, keywords):
            continue

        display = f"{title} ({place})" if place else title
        posts.append({"title": display, "link": url, "date": date_val})

    logger.info("%s: 위원회 %d개, 통과 %d건", name or url, len(rows), len(posts))
    return posts


_CA_BUNDLE = None


def _ca_bundle():
    """certifi 루트 + intermediates.pem(구청이 안 보내는 중간 인증서)을 합친 검증 묶음 — 검증은 그대로 한다."""
    global _CA_BUNDLE
    if _CA_BUNDLE is None:
        import certifi
        import tempfile
        extra = os.path.join(os.path.dirname(os.path.abspath(__file__)), "intermediates.pem")
        fd, path = tempfile.mkstemp(suffix=".pem")
        with os.fdopen(fd, "w") as out:
            out.write(open(certifi.where()).read())
            if os.path.exists(extra):
                out.write("\n" + open(extra).read())
        _CA_BUNDLE = path
    return _CA_BUNDLE


def _get(url, method="GET", data=None, referer=None):
    """읽기 전용 GET/POST. 구청 몇 곳(성동·중구)은 중간 인증서를 안 보내 파이썬 검증이 늘 실패했다
    (브라우저·curl 은 스스로 채워 열림 · 11/30 실측) — 그 중간 인증서를 intermediates.pem 에 두고 함께 검증한다."""
    return requests.request(
        method, url, data=data, verify=_ca_bundle(), timeout=(20, 40),
        headers={"User-Agent": USER_AGENT, "Referer": referer or url},
    )


def _page_encoding(response):
    """쪽이 EUC-KR 이라고 밝히면 cp949, 아니면 utf-8 (서대문구는 EUC-KR 이라 utf-8 로 읽으면 제목이 깨져 거름 0건이었다 · 11/30)."""
    head = response.content[:3000].lower()
    if b"euc-kr" in head or b"ks_c_5601" in head or "euc-kr" in (response.headers.get("content-type") or "").lower():
        return "cp949"
    return "utf-8"


def scrape_eminwon(url, keywords, row_keywords=(), name=""):
    """구청 전자민원(eminwon) 고시공고 목록 — 홈페이지 고시공고 화면이 iframe 으로 부르는 같은 POST(11/30 서초 실측).

    주소 꼴: https://eminwon.<구>.go.kr/emwp/gov/mogaha/ntis/web/ofr/action/OfrAction.do?not_ancmt_se_code=01,02,04
    """
    from urllib.parse import parse_qs, urlparse
    u = urlparse(url)
    q = parse_qs(u.query)
    base = f"{u.scheme}://{u.netloc}{u.path}"
    code = (q.get("not_ancmt_se_code") or ["01,02,04"])[0]
    data = {
        "jndinm": "OfrNotAncmtEJB", "context": "NTIS", "method": "selectListOfrNotAncmt",
        "methodnm": "selectListOfrNotAncmtHomepage", "homepage_pbs_yn": "Y", "subCheck": "Y",
        "ofr_pageSize": "30", "not_ancmt_se_code": code,
        "title": "고시공고", "countYn": "Y", "pageIndex": "1", "Key": "B_Subject",
    }
    list_page = f"{u.scheme}://{u.netloc}/emwp/jsp/ofr/OfrNotAncmtLSub.jsp?not_ancmt_se_code={code}"
    response = _get(base, method="POST", data=data, referer=list_page)
    response.encoding = _page_encoding(response)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    rows = soup.select("table tr")
    posts = []
    for row in rows:
        tds = row.find_all("td")
        if len(tds) < 5:
            continue
        number, title = tds[1].get_text(" ", strip=True), tds[2].get_text(" ", strip=True)
        if len(title) < 3:
            continue
        if keywords and not title_matches(title, keywords):
            continue
        if row_keywords and not any(k in row.get_text(" ", strip=True) for k in row_keywords):
            continue
        date_val = pick_posting_date(DATE_ALL_RE.findall(tds[4].get_text(" ", strip=True)))
        # 글 하나 열기도 POST 라 주소로 못 건넨다 — 목록 화면 주소(고시공고 번호는 제목 옆에)
        posts.append({"title": f"{title} [{number}]" if number else title, "link": list_page, "date": date_val})
    logger.info("%s: 행 %d개 파싱, 필터 통과 %d건", name or url, len(rows), len(posts))
    return posts


def scrape_board(url, keywords, row_keywords=(), name=""):
    if "openapi.seoul.go.kr" in url:
        return scrape_seoul_api(url, keywords, row_keywords, name)
    if "urban.seoul.go.kr" in url and ".json" in url:
        return scrape_urban(url, keywords, row_keywords, name)
    if "commission.eseoul.go.kr" in url:
        return scrape_commission(url, keywords, row_keywords, name)
    """게시판 목록에서 (제목, 링크, 날짜) 목록을 추출한다. jejeboard의 검증된 로직."""
    if "/ofr/action/OfrAction.do" in url:
        return scrape_eminwon(url, keywords, row_keywords, name)
    last_error = None
    for attempt in range(FETCH_ATTEMPTS):
        try:
            response = _get(url)
            response.encoding = _page_encoding(response)
            response.raise_for_status()
            break
        except Exception as e:
            last_error = e
            if attempt < FETCH_ATTEMPTS - 1:
                delay = RETRY_BACKOFF_SECONDS * (2 ** attempt)
                logger.info(
                    "retrying %s in %ss after error: %s", name or url, delay, e
                )
                time.sleep(delay)
    else:
        raise last_error
    soup = BeautifulSoup(response.text, "html.parser")

    rows = soup.select(
        "table tbody tr, .board-list tr, .bbs-list tr, .list_type li, "
        ".news-list li, .search-result-list li, .list-wrap li, "
        ".bdList > ul > li"
    )
    if not rows:
        rows = soup.select(".title, .subject, .txt_left, .tit")

    posts = []
    for row in rows:
        # 제목 전용 칸/클래스를 먼저 사용한다. 일부 고시공고 표의 첫 링크는
        # 제목이 아니라 고시 번호라 단순히 첫 <a>를 고르면 키워드를 놓친다.
        title_elem = row.select_one(".subject a, .tit a, .title a")
        if not title_elem:
            title_elem = row.select_one(".subject, .tit, .title, .s a, a")
        if not title_elem:
            continue

        title = title_elem.get_text(strip=True)
        if len(title) < 3:
            continue

        if keywords and not title_matches(title, keywords):
            continue

        # 부서 필터: 제목이 아닌 행 전체 텍스트(부서명 칸 포함)에서 찾는다
        if row_keywords:
            row_text = row.get_text(" ", strip=True)
            if not any(k in row_text for k in row_keywords):
                continue

        link = title_elem.get("href", "")
        if not link or "#" in link or "javascript" in link:
            parent_a = row.find_parent("a") or row.find("a")
            if parent_a:
                link = parent_a.get("href", "")

        if not link or "javascript" in link:
            full_link = url  # 자바스크립트로만 열리는 글은 게시판 주소로 안내
        else:
            full_link = urljoin(url, link)
        # 12/3: 영등포구청 글 주소가 「http://www.ydp.go.kr:443/...」(http 에 https 포트)로 와서 폰에서 안 열림 → https 로 고침
        full_link = re.sub(r"^http://([^/:]+):443(?=/|$)", r"https://\1", full_link)

        # 행에서 날짜를 모두 모아 공고일을 고른다(게시기간 종료일 등 미래 날짜 배제).
        date_candidates = DATE_ALL_RE.findall(row.get_text(" ", strip=True))
        date_val = pick_posting_date(date_candidates)

        posts.append({"title": title, "link": full_link, "date": date_val})

    # 0건일 때 '읽기 실패'인지 '필터에 걸린 글이 없는 것'인지 구분할 수 있게 남긴다
    logger.info("%s: 행 %d개 파싱, 필터 통과 %d건", name or url, len(rows), len(posts))
    return posts


# ── 첨부파일을 파일로 같이 보내기(12/15 파라님 「미리보기 누르면 깨져 나옴」) ──
# 구청 게시판의 「미리보기」 주소는 폰 인앱 브라우저에서 HTML 소스가 그대로 나온다. 직접 다운로드 링크로 받아 sendDocument 로 보낸다.
# 게시판마다 첨부 꼴이 달라 호스트별로 한 줄씩 더한다(못 찾으면 글만 · 실패는 로그에만 적고 글 발송은 막지 않음).
ATTACH_RULES = {
    # 호스트: 다운로드 링크 href 에 들어 있는 낱말
    "www.sd.go.kr": "downloadBbsFile.do",
}
ATTACH_EXTS = (".pdf", ".hwp", ".hwpx")
ATTACH_MAX_COUNT = 6                    # 한 공고에서 앞 6개까지
ATTACH_MAX_BYTES = 20 * 1024 * 1024     # 한 공고 합 20MB(텔레 봇 상한)
ATTACH_DAILY_MAX = 30                   # 하루 받기 상한(살살)


def attachment_links(html, base_url):
    """글 상세 HTML 에서 (파일명, 다운로드 주소, 식별키) 목록을 뽑는다. 규칙 없는 호스트면 빈 목록."""
    from urllib.parse import urlparse

    host = urlparse(base_url).netloc
    needle = ATTACH_RULES.get(host)
    if not needle:
        return []
    soup = BeautifulSoup(html, "html.parser")
    out, seen_keys = [], set()
    for a in soup.find_all("a", href=True):
        href = re.sub(r"\s+", "", a["href"])
        if needle not in href:
            continue
        key = href.split("?", 1)[-1]
        if key in seen_keys:
            continue
        seen_keys.add(key)
        label = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
        label = re.sub(r"^(pdf|hwpx?|zip|xlsx?|docx?)\s*파일\s*", "", label, flags=re.I)
        out.append((label, urljoin(base_url, href), key))
    return out


def send_document(token, chat_id, filename, content, caption):
    import check_once

    wait = check_once._last_send_at + check_once.SEND_INTERVAL - time.time()
    if wait > 0:
        time.sleep(wait)
    r = requests.post(
        f"https://api.telegram.org/bot{token}/sendDocument",
        data={"chat_id": chat_id, "caption": caption[:1000]},
        files={"document": (filename, content)},
        timeout=120,
    )
    check_once._last_send_at = time.time()
    r.raise_for_status()


def send_attachments(token, chat_id, entry, post, today=None):
    """새 공고 글 바로 뒤에 첨부(.pdf·.hwp·.hwpx)를 파일로 보낸다. 보낸 첨부는 entry['files'] 에 적어 다시 안 보낸다."""
    link = post.get("link", "")
    from urllib.parse import urlparse

    if urlparse(link).netloc not in ATTACH_RULES or link.rstrip("/").endswith(".do"):
        return 0
    today = today or datetime.now(KST).strftime("%Y-%m-%d")
    day = entry.setdefault("files_day", {"date": today, "n": 0})
    if day.get("date") != today:
        day["date"], day["n"] = today, 0
    try:
        r = _get(link)
        r.encoding = _page_encoding(r)
        r.raise_for_status()
        links = attachment_links(r.text, link)
    except Exception as e:
        logger.warning("첨부 목록 못 읽음 [%s] %s: %s", entry.get("name"), post["title"], e)
        return 0
    sent_keys = entry.setdefault("files", [])
    links = [x for x in links if x[2] not in sent_keys]
    if not links:
        return 0
    total = len(links)
    picked, size, extra = [], 0, []
    sent = 0
    for i, (label, url, key) in enumerate(links, 1):
        if i > ATTACH_MAX_COUNT:
            extra.append(url)
            continue
        if day["n"] >= ATTACH_DAILY_MAX:
            logger.info("첨부 하루 상한 — 원문 링크만 [%s]", post["title"])
            extra.append(url)
            continue
        try:
            time.sleep(2)  # 살살
            resp = _get(url, referer=link)
            resp.raise_for_status()
            data = resp.content
        except Exception as e:
            logger.warning("첨부 받기 실패 [%s] %s: %s", post["title"], label, e)
            extra.append(url)
            continue
        name = label or "첨부"
        if not name.lower().endswith(ATTACH_EXTS):
            cd = resp.headers.get("Content-Disposition", "")
            m = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", cd)
            if m:
                from urllib.parse import unquote
                name = unquote(m.group(1))
        if not name.lower().endswith(ATTACH_EXTS):
            logger.info("첨부 형식 밖이라 건너뜀 [%s] %s", post["title"], name)
            continue
        if size + len(data) > ATTACH_MAX_BYTES:
            logger.info("첨부 합 20MB 넘어 원문 링크만 [%s] %s", post["title"], name)
            extra.append(url)
            continue
        try:
            send_document(token, chat_id, name, data, f"{post['title']}\n첨부 {i}/{total}")
        except Exception as e:
            logger.warning("첨부 발송 실패 [%s] %s: %s", post["title"], name, e)
            continue
        size += len(data)
        sent += 1
        day["n"] += 1
        sent_keys.insert(0, key)
        logger.info("notified: [%s] 첨부 %s", entry.get("name"), name)
    del sent_keys[SEEN_KEEP:]
    if extra:
        send_message(token, chat_id, "📎 못 보낸 첨부(원문 링크)\n" + "\n".join(extra), disable_preview=True)
    return sent


def post_key(post):
    # 링크는 순번/토큰 등 가변 값이 섞이는 게시판이 있어 제목+날짜로 식별한다
    return f"{post['title']}#{post['date']}"


def load_seen(boards=()):
    """확인한 공고 기록을 읽고, 키를 '게시판 이름' 기준으로 정규화한다.

    과거에는 게시판 주소를 키로 썼는데, 주소의 쿼리스트링만 손봐도(예: 한 번에
    받는 목록 수를 pageSize=10 → 30으로 늘리는 조정) 그 게시판이 '새 게시판'으로
    취급돼 기록이 사라졌다. 그러면 목록에 남아 있던 과거 공고 전부가 '새 공고'로
    다시 알림되는 사고가 난다. 이름은 잘 바뀌지 않으니 이름을 키로 쓴다.
    """
    if not os.path.exists(SEEN_FILE):
        return {}
    with open(SEEN_FILE, encoding="utf-8") as f:
        raw = json.load(f)

    url_to_name = {b["url"]: b["name"] for b in boards}
    seen = {}
    for key, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        # 예전 형식(주소 키)은 boards.txt의 이름으로 옮긴다. 주소가 바뀐 경우엔
        # 기록 안에 남아 있는 name을 쓴다.
        name = url_to_name.get(key) or entry.get("name") or key
        existing = seen.get(name)
        if existing is None:
            seen[name] = entry
            continue
        # 같은 이름의 기록이 둘(옛 주소·새 주소) 있으면 합친다 — 중복 알림 방지.
        merged_keys = list(dict.fromkeys(existing.get("keys", []) + entry.get("keys", [])))
        seen[name] = {
            "name": name,
            "keys": merged_keys[:SEEN_KEEP],
            # 한쪽이라도 정상 기록이면 '읽기 실패' 표시는 없앤다.
            **({"error": True} if existing.get("error") and entry.get("error") else {}),
        }
    return seen


def save_seen(seen):
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(seen, f, ensure_ascii=False, indent=2)
        f.write("\n")


def fetch_all(boards):
    results = {}
    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as executor:
        futures = {
            executor.submit(
                scrape_board, b["url"], b["keywords"], b["row_keywords"], b["name"]
            ): b["url"]
            for b in boards
        }
        for future in as_completed(futures):
            url = futures[future]
            try:
                results[url] = future.result()
            except Exception as e:
                logger.warning("failed to fetch %s: %s", url, e)
                results[url] = None
    return results


def flush_digest(token, chat_id, name, entry, new_posts, now=None):
    """묶음 게시판: 새 글은 entry['pending'] 에 모으고, DIGEST_HOUR 시 뒤 그날 첫 바퀴에 한 통으로 보낸다.

    보내기에 실패하면 pending 이 그대로 남아 다음 바퀴에 다시 보낸다.
    """
    now = now or datetime.now(KST)
    pending = entry.setdefault("pending", [])
    for post in reversed(new_posts):  # 오래된 글부터
        pending.append(post)
        entry["keys"].insert(0, post_key(post))
        logger.info("묶음에 담음: [%s] %s", name, post["title"])
    today = now.strftime("%Y-%m-%d")
    if not pending or now.hour < DIGEST_HOUR or entry.get("digest_sent") == today:
        return False
    shown = pending[-DIGEST_MAX:]
    lines = [f"📰 {name} — 정비 관련 {len(pending)}건"]
    for post in shown:
        date_part = f" ({post['date']})" if post.get("date") else ""
        lines.append(f"· {post['title']}{date_part}\n{post['link']}")
    if len(pending) > len(shown):
        lines.append(f"· 앞선 {len(pending) - len(shown)}건 줄임")
    send_message(token, chat_id, "\n".join(lines), disable_preview=True)
    logger.info("notified: [%s] 하루 묶음 %d건", name, len(pending))
    entry["pending"] = []
    entry["digest_sent"] = today
    return True


def main():
    boards = load_boards()
    if not boards:
        logger.info("boards.txt에 등록된 게시판이 없습니다.")
        return

    token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat_id = os.environ["TELEGRAM_CHAT_ID"]

    seen = load_seen(boards)
    results = fetch_all(boards)

    started = []
    failed = []
    try:
        for board in boards:
            url, name = board["url"], board["name"]
            entry = seen.get(name)  # 기록 키는 게시판 이름 (load_seen 참고)
            posts = results.get(url)

            if posts is None:
                if entry is None:
                    failed.append(name)
                    seen[name] = {"name": name, "keys": [], "error": True}
                continue

            # 대상 밖(재건축·지역주택·역세권 · 관리처분 뒤 단계)은 알림도 기록도 안 한다 — keywords.out_of_scope(11/30)
            dropped = [p for p in posts if keyword_presets.out_of_scope(p["title"])]
            if dropped:
                posts = [p for p in posts if p not in dropped]
                logger.info("%s: 대상 밖 %d건 뺌", name, len(dropped))
            keys = [post_key(p) for p in posts]

            if entry is None or entry.get("error"):
                # 새로 등록된 게시판: 기존 공고는 알림 없이 기준선으로 저장
                seen[name] = {"name": name, "keys": keys[:SEEN_KEEP]}
                started.append(name)
                logger.info("started watching %s (%d posts)", name, len(posts))
                continue

            known = set(entry["keys"])
            new_posts = [p for p in posts if post_key(p) not in known]
            if board.get("digest"):
                flush_digest(token, chat_id, name, entry, new_posts)
                new_posts = []
            for post in reversed(new_posts):  # 오래된 공고부터 순서대로 발송
                date_part = f" ({post['date']})" if post["date"] else ""
                # 번호부여·동의서처럼 동의 절차가 실제로 시작된 공고는 빨간
                # 표시로 구분한다 — 설명회·공람 예고보다 훨씬 중요한 신호다.
                icon = "🔴" if title_matches(post["title"], keyword_presets.URGENT) else "📋"
                send_message(
                    token, chat_id,
                    f"{icon} [{name}] 새 공고{date_part}\n{post['title']}\n{post['link']}",
                )
                entry["keys"].insert(0, post_key(post))
                logger.info("notified: [%s] %s", name, post["title"])
                try:
                    send_attachments(token, chat_id, entry, post)
                except Exception as e:  # 첨부 실패가 글 발송·기록을 막지 않게
                    logger.warning("첨부 처리 실패 [%s] %s: %s", name, post["title"], e)

            entry["name"] = name
            entry["keys"] = entry["keys"][:SEEN_KEEP]

        if started:
            if len(started) == 1:
                text = f"📋 '{started[0]}' 게시판 감시를 시작했습니다. 새 공고가 올라오면 알려드릴게요."
            else:
                text = (
                    f"📋 게시판 {len(started)}개 감시를 시작했습니다: "
                    f"{', '.join(started)}. 새 공고가 올라오면 알려드릴게요."
                )
            send_message(token, chat_id, text)

        if failed:
            send_message(
                token, chat_id,
                f"⚠️ 다음 게시판을 읽지 못했습니다: {', '.join(failed)}\n"
                "boards.txt의 주소를 확인해주세요.",
            )

        # boards.txt에서 지워진 게시판의 기록은 정리 (이름 기준)
        board_names = {b["name"] for b in boards}
        seen = {n: seen[n] for n in seen if n in board_names}
    finally:
        save_seen(seen)


if __name__ == "__main__":
    main()
