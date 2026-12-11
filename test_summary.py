"""요약 시험(인터넷 없이)."""
import summarize as S

매물 = ["https://cafe.naver.com/x/1", "프리미엄", "12억", "현재 필요한 자금", "11억 7000만원", "주거면적", "84배정",
        "프리미엄", "12억 5000만원", "연락처", "010.0000.0000"]
assert S.listings(매물) == ["프리미엄 12억 · 필요 자금 11억 7000만원 · 면적 84배정", "프리미엄 12억 5000만원"]

글 = ["제목 서울 아파트 하락", "서울 아파트값이 2주 연속 하락했다.", "송파가 0.58% 내렸다.", "날씨가 참 좋은 하루였던 것 같다.",
      "전세는 0.10% 올랐다고 한다.", "출처 : 어느 신문 https://example.com"]
뽑 = S.key_sentences(글, "제목 서울 아파트 하락")
assert len(뽑) == 3 and any("0.58%" in x for x in 뽑) and not any("출처" in x for x in 뽑)
assert S.listings(글) == []
assert S.listings(["매매가", "대지권 3.3㎡당"]) == []
assert S._thin(["제목", "https://cafe.naver.com/x/1"], "제목")
S.fetch_lines = lambda link, title: []
assert S.message("b", "t", "L") == "🔔 [b] 새 글 등록\nt\nL"
print("통과")
