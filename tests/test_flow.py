"""통합 버전 흐름 테스트: 업로드(프로파일만) → 매핑 시작 → 질문 답변 → 승인 → 실행. OpenAI는 흉내 낸다."""
import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import agent, workflow

CSV = """forbes_url,company,region,asset_value
http://f/icbc/,ICBC Ltd,China,3124900000000
http://f/acer/,Acer Inc,United States of America,9000000000
http://f/x/,X Corp,Taiwan,
"""
COUNTRIES = "Country Name,Country Short Name\nChina,\nTaiwan,\nUnited States,US\n"
SCHEMA = {"required": ["id"], "properties": {
    "id": {"type": "string", "description": "Identifier of the company."},
    "name": {"type": "string", "description": "Name of the company without legal-form suffixes such as Ltd, Inc."},
    "country": {"type": "string", "description": "Country name.", "x-pydi-taxonomy": "x/countries.csv",
                "x-pydi-taxonomy-column": "Country Name", "x-pydi-taxonomy-alias-columns": ["Country Short Name"]},
    "assets": {"type": "integer", "description": "Total assets of the company in US$.", "minimum": 0,
               "maximum": 4000000000000}}}


def proposal(target, sources, transform="passthrough", **params):
    base = {"cast_to": None, "factor": None, "input_formats": None, "separator": None,
            "remove_suffixes": None, "remove_parenthetical": None, "lookup_pairs": None}
    return {"target": target, "sources": sources, "transform": transform, "params": {**base, **params},
            "source_unit": None, "target_unit": None, "reason": "정의와 샘플이 일치합니다.", "evidence_ids": [], "confidence": "high", "confidence_reason": "이름·값·metadata가 일치합니다.", "missing_strategy": "keep", "missing_reason": "개체별 사실 값입니다.",
            "needs_confirmation": False, "question": None, "answer_options": []}


def fake_openai(payload, timeout):
    name = payload.get("response_format", {}).get("json_schema", {}).get("name")
    if name == "airesult":
        body = json.loads(payload["messages"][1]["content"])
        assert "documents" in body  # Source file metadata 근거(RAG)를 함께 보낸다
        return {"content": json.dumps({"rules": [
            proposal("id", ["forbes_url"]), proposal("name", ["company"], "clean_text", remove_suffixes=["Ltd", "Inc", "Corp"]),
            proposal("country", ["region"]), proposal("assets", ["asset_value"], "cast", cast_to="integer")]})}
    if name == "aivaluetable":
        body = json.loads(payload["messages"][1]["content"])
        assert {"value": "United States", "includes": ["US"]} in body["standards"]   # 별칭·하위 분류를 참고 자료로 보낸다
        return {"content": json.dumps({"pairs": [
            {"source": v, "matched": "US" if "America" in v else None, "confidence": "high", "reason": "같은 나라"}
            for v in body["values"]]})}
    raise AssertionError("예상하지 못한 요청")


class CombinedFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def create(self, refs, ai=False, mapping=True):
        key = ("test", "fake") if ai else ("", "none")
        with patch("backend.llm.openai_settings", return_value=key), patch("backend.llm._post", side_effect=fake_openai):
            session = workflow.create([{"name": "forbes.csv", "text": CSV}], SCHEMA, refs, use_ai=ai,
                                            folder=self.tmp / f"s{len(list(self.tmp.iterdir()))}")
            if mapping:
                workflow.start_mapping(session)
            return session

    def test_mapping_without_api_shows_error_instead_of_local(self):
        with patch("backend.llm.openai_settings", return_value=("", "none")):
            s = workflow.create([{"name": "forbes.csv", "text": CSV}], SCHEMA, [], folder=self.tmp / "noai")
            with self.assertRaises(ValueError) as error:
                workflow.start_mapping(s)          # 화면 경로: 로컬 매핑으로 바꾸지 않는다
        self.assertIn("OpenAI API에 연결할 수 없습니다", str(error.exception))
        self.assertEqual(s.rules(), [])
        self.assertIsNone(s.public()["mapping"])   # 매핑하지 않은 상태 그대로 (키를 고친 뒤 다시 시도)

    def test_upload_profiles_only_without_llm(self):
        calls = []
        with patch("backend.llm.openai_settings", return_value=("test", "fake")), \
                patch("backend.llm._post", side_effect=lambda *a: calls.append(a)):
            s = workflow.create([{"name": "forbes.csv", "text": CSV}], SCHEMA, [], folder=self.tmp / "p")
        self.assertEqual(calls, [])                      # 업로드·프로파일 단계에서는 외부 호출 없음
        self.assertEqual(s.rules(), [])
        self.assertIsNone(s.public()["mapping"])
        self.assertEqual(s.data["files"][0]["profile"]["rows"], 3)
        with self.assertRaises(ValueError):
            workflow.execute(s)                    # 매핑 전에는 실행할 수 없음

    def test_source_file_metadata_is_indexed_for_rag(self):
        meta = {"variableMeasured": [{"name": "asset_value", "description": "Total assets", "unitText": "billion USD"}]}
        refs = [{"name": "countries.csv", "text": COUNTRIES},
                {"name": "forbes_metadata.json", "text": json.dumps(meta)},
                {"name": "notes.csv", "text": "a\n1\n"}]
        s = self.create(refs, mapping=False)
        roles = {r["name"]: r["role"] for r in s.data["references"]}
        self.assertEqual(roles, {"countries.csv": "taxonomy", "forbes_metadata.json": "metadata"})
        self.assertEqual(s.kb.column_doc("forbes", "asset_value").unit, "billion USD")   # Source file metadata 검색 가능
        self.assertTrue(any("notes.csv" in n for n in s.data["notes"]))                  # Taxonomy도 metadata도 아님
        self.assertIn("country", s.taxonomies)

    def test_schema_required(self):
        with self.assertRaises(ValueError):
            workflow.create([{"name": "a.csv", "text": "a\n1\n"}], None, [], folder=self.tmp / "x")

    def test_ai_flow_end_to_end(self):
        s = self.create([{"name": "countries.csv", "text": COUNTRIES}], ai=True)
        rules = {r.target: r for r in s.rules()}
        self.assertEqual(rules["country"].transform, "lookup")
        self.assertEqual(rules["id"].status, "READY")                       # 승인 단계 없음: 매핑된 규칙은 그대로 실행 대상
        # 정의서가 없으므로 자산 단위는 사용자에게 묻는다.
        self.assertEqual(rules["assets"].status, "NEEDS_CONFIRMATION")
        workflow.answer(s, rules["assets"].id, 0, None)  # 이미 US$ (×1)
        for rule in s.rules():
            if rule.status == "READY" and rule.sources:
                workflow.approve(s, rule.id)
        workflow.execute(s)
        with (s.folder / "output" / "forbes_standardized.csv").open(encoding="utf-8") as handle:
            out = list(csv.DictReader(handle))
        self.assertEqual([o["country"] for o in out], ["China", "United States", "Taiwan"])
        self.assertEqual([o["name"] for o in out], ["ICBC", "Acer", "X"])

    def test_rule_conversation_resumes_with_its_own_history(self):
        session = self.create([{"name": "countries.csv", "text": COUNTRIES}])
        with patch("backend.llm.openai_settings", return_value=("test", "fake")), \
                patch("backend.agent.llm.chat", return_value={"content": "확인했습니다."}) as chat:
            agent.chat(session, "원본은 달러 단위입니다", "f0.assets")
            agent.chat(session, "국가명은 본사 기준입니다", "f0.country")
            agent.chat(session, "앞서 말한 단위로 진행해 주세요", "f0.assets")
        messages = chat.call_args.args[0][1:]   # 규칙(f0.assets)의 대화만 이어서 보낸다
        self.assertEqual([m["content"] for m in messages], ["원본은 달러 단위입니다", "확인했습니다.", "앞서 말한 단위로 진행해 주세요"])

    def test_run_requires_all_rules_reviewed(self):
        from fastapi import HTTPException
        from backend.main import run_session
        session = self.create([{"name": "countries.csv", "text": COUNTRIES}])
        with self.assertRaises(HTTPException):
            run_session(session.id)   # 확인·승인이 남아 있으면 실행하지 않는다

    def test_strength_comes_only_from_llm_confidence(self):
        session = self.create([{"name": "countries.csv", "text": COUNTRIES}], ai=True)
        for rule in session.rules():
            self.assertTrue(all(e.kind == "document" for e in rule.evidence))   # 근거 = LLM이 인용한 metadata만
            if rule.sources:
                self.assertEqual(rule.confidence, "high")                        # 가짜 LLM 응답의 확신도
                self.assertEqual(rule.strength, "strong")
        rid = next(r.id for r in session.rules() if r.target == "assets")
        answered = workflow.answer(session, rid, 0, None)
        self.assertEqual(answered.strength, "strong")                            # 사용자 답변은 강도를 바꾸지 않는다
        self.assertEqual(answered.answered_kinds, ["unit"])                     # 답한 질문 종류로만 기록
        self.assertTrue(all(e.kind == "document" for e in answered.evidence))
        self.assertTrue(any("질문 답변" in h["note"] for h in answered.history)) # 변경 이력에 남는다

    def test_wrong_answer_can_be_reopened(self):
        session = self.create([{"name": "countries.csv", "text": COUNTRIES}], ai=True)   # assets ← asset_value는 AI가 매칭
        rid = next(r.id for r in session.rules() if r.target == "assets")
        before = session.rule(rid)
        self.assertEqual(before.question.kind, "unit")
        workflow.answer(session, rid, 1, None)                     # 실수로 '천 단위 (×1,000)' 선택
        self.assertEqual(session.rule(rid).params.factor, 1000)
        self.assertEqual([i["rule"] for i in session.public()["reopenable"]], [rid])
        reopened = workflow.reopen(session, rid)                   # 다시 선택
        self.assertEqual(reopened.question.kind, "unit")          # 질문이 다시 열린다
        self.assertEqual(reopened.params.factor, before.params.factor)
        self.assertEqual(reopened.status, before.status)
        self.assertGreater(reopened.version, before.version)      # 이력은 남는다
        self.assertEqual(session.public()["reopenable"], [])
        fixed = workflow.answer(session, rid, 0, None)             # 이번엔 ×1 → '단위 환산 ×1' 대신 정수 변환
        self.assertEqual((fixed.transform, fixed.params.factor), ("cast", None))
        with self.assertRaises(ValueError):
            workflow.reopen(session, "f0.id")                      # 답한 적 없는 규칙

    def test_agent_can_search_source_file_metadata(self):
        names = {t["function"]["name"] for t in agent.TOOLS}
        self.assertIn("search_documents", names)


if __name__ == "__main__":
    unittest.main()
