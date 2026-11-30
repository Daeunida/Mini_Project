"""Taxonomy 값 연결: 파일 대응표 → 남은 값 전부 LLM(계층 참고) → 하위 분류 이름은 서버가 표준값으로 올린다."""
import unittest
from unittest.mock import patch

from backend.ai_mapping import AIValueTable, build_value_table, review_standard_values
from backend.knowledge import Taxonomy
from backend.rules import Params, Rule
from backend.semantic import unlinked_stats

GICS = ("Sector Code,Sector Name,Industry Code,Industry Name,Sub-Industry Code,Sub-Industry Name\n"
        "15,Materials,151040,Metals & Mining,15104030,Gold\n"
        "15,Materials,151040,Metals & Mining,15104050,Steel\n"
        "35,Health Care,352010,Biotechnology,35201010,Biotechnology\n"
        "40,Financials,402030,Capital Markets,40203010,Asset Management & Custody Banks\n")


def rule():
    return Rule(id="r", file="a.csv", target="industry", candidates=["sector"], sources=["sector"], transform="lookup",
                params=Params(taxonomy="gics.csv", on_missing="keep"), status="READY")


class ValueTableTest(unittest.TestCase):
    def setUp(self):
        self.tax = Taxonomy("gics.csv", GICS, "Industry Name")

    def test_reference_has_hierarchy(self):
        ref = {r["value"]: r for r in self.tax.reference()}
        self.assertEqual(ref["Metals & Mining"], {"value": "Metals & Mining", "group": "Materials", "includes": ["Gold", "Steel"]})
        self.assertNotIn("includes", ref["Biotechnology"])           # 자기 이름과 같은 하위 분류는 빼기

    def test_all_values_go_to_llm_and_sub_industry_is_lifted(self):
        rows = [{"sector": v} for v in ["Gold", "Gold mining", "Technology", "Asset management", "Wikipedia list"]
                + [f"v{i}" for i in range(350)]]                      # 한도 없이 전부 보낸다
        sent = []

        def fake(instructions, payload, model, **kw):
            sent.extend(payload["values"])
            answers = {"Gold mining": ("Gold", "high"), "Asset management": ("Asset Management & Custody Banks", "medium"),
                       "Technology": ("Biotechnology", "low")}
            return AIValueTable.model_validate({"pairs": [
                {"source": v, "matched": answers.get(v, (None, "low"))[0], "confidence": answers.get(v, (None, "low"))[1],
                 "reason": "테스트"} for v in payload["values"]]})
        r = rule()
        with patch("backend.llm.structured", side_effect=fake):
            build_value_table(r, rows, self.tax, use_ai=True)
        self.assertNotIn("Gold", sent)                                 # 파일 대응표로 바로 풀리는 값은 안 보냄
        self.assertEqual(len(sent), 354)
        self.assertEqual(r.params.table["Gold mining"], "Metals & Mining")      # 하위 분류 → 표준값
        self.assertEqual(r.params.table["Asset management"], "Capital Markets")
        self.assertIsNone(r.params.table["Technology"])                # 확신도 낮음은 사용자 확인
        self.assertIn("AI 추정", r.params.table_note["Technology"])
        self.assertIsNone(r.params.table["Wikipedia list"])

    def test_values_without_standard_keep_original_without_question(self):
        r = rule()
        r.params.table, r.params.table_origin = {"Soviet-era trust": None}, {"Soviet-era trust": "ai"}
        review_standard_values(r, [{"sector": "Soviet-era trust"}, {"sector": "Gold"}], self.tax)
        self.assertEqual(r.status, "READY")                            # AI가 검토했지만 표준값이 없음 → 원본 유지, 질문 없음
        r2 = rule()                                                    # AI가 검토하지 못한 값(호출 실패 등)은 질문
        review_standard_values(r2, [{"sector": "Unknown thing"}], self.tax)
        self.assertEqual(r2.status, "NEEDS_CONFIRMATION")

    def test_unlinked_share_counts_rows(self):
        r = rule()
        r.params.table, r.params.table_origin = {"Mystery": None}, {"Mystery": "ai"}
        rows = [{"sector": "Gold"}, {"sector": "Mystery"}, {"sector": "Mystery"}, {"sector": ""}]
        self.assertEqual(unlinked_stats(r, rows, self.tax), {"values": 1, "rows": 2, "total": 3})


if __name__ == "__main__":
    unittest.main()
