"""첨부 링크 뽑기 시험 — 성동구 글 상세 꼴(12/15 실측): 미리보기는 빼고 다운로드 링크만.
실행:  python test_attachments.py
"""
import check_boards as c

HTML = """
<ul>
<li><a href="/previewBbs.do?atchmnflNo=328601&bbsNo=166&nttNo=364285">미리보기</a>
<a href="/
    main
    
    /downloadBbsFile.do?key=1307&atchmnflNo=328601&bbsNo=166&nttNo=364285"><span>pdf파일</span>주택재개발사업 입안 요청서.pdf</a></li>
<li><a href="/previewBbs.do?atchmnflNo=328602&bbsNo=166&nttNo=364285">미리보기</a>
<a href="/main/downloadBbsFile.do?key=1307&atchmnflNo=328602&bbsNo=166&nttNo=364285">pdf파일[붙임2] 반대동의서.pdf</a></li>
<li><a href="/main/downloadBbsFile.do?key=1307&atchmnflNo=328602&bbsNo=166&nttNo=364285">같은 첨부 중복</a></li>
</ul>
"""
BASE = "https://www.sd.go.kr/main/selectBbsNttView.do?bbsNo=166&nttNo=364285"

r = c.attachment_links(HTML, BASE)
assert len(r) == 2, r
assert r[0][1] == "https://www.sd.go.kr/main/downloadBbsFile.do?key=1307&atchmnflNo=328601&bbsNo=166&nttNo=364285", r[0]
assert r[0][0].endswith("입안 요청서.pdf") and not r[0][0].startswith("pdf"), r[0]
assert r[1][0] == "[붙임2] 반대동의서.pdf", r[1]
assert all("preview" not in x[1].lower() for x in r)
# 규칙 없는 호스트는 빈 목록(글만 — 지금과 같음)
assert c.attachment_links(HTML, "https://www.example.go.kr/view") == []
print("ok")
