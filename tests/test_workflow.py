"""업로드 → AI 규칙 → 확인 질문 → 승인 → 실행·검증 → Agent 수정안까지 한 번에 확인한다. (OpenAI는 흉내)"""
import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import agent, workflow
from tests.test_ai_mapping import proposal

CSV = """forbes_url,company,region,business_segment,asset_value
http://f/icbc/,ICBC Ltd,China,Major Banks,3124900000000
http://f/acer/,Acer Inc,"Taiwan, Province of China[a]",Computer Hardware,9000000000
http://f/x/,X Corp,United States of America,Regional Banks,
"""
META = {"variableMeasured": [
    {"name": "forbes_url", "description": "Forbes URL identifying the company entry", "unitText": "URL"},
    {"name": "asset_value", "description": "Total assets of the company", "unitText": "billion USD"}]}
COUNTRIES = "Country Name\nChina\nTaiwan\nUnited States\n"
INDUSTRIES = "Industry Name\nBanks\nTechnology Hardware Storage & Peripherals\n"
SCHEMA = {"required": ["id", "assets"], "properties": {
    "id": {"type": "string", "description": "Identifier of the company."},
    "name": {"type": "string", "description": "Name of the company without legal-form suffixes such as Ltd, Inc."},
    "country": {"type": "string", "description": "Country name (CLDR).", "x-pydi-taxonomy": "x/countries.csv",
                "x-pydi-taxonomy-column": "Country Name"},
    "industry": {"type": "string", "description": "Industry.", "x-pydi-taxonomy": "x/industries.csv",
                 "x-pydi-taxonomy-column": "Industry Name"},
    "assets": {"type": "integer", "description": "Total assets of the company in US$.", "minimum": 0,
               "maximum": 4000000000000}}}

AI_RULES = [
    proposal("id", ["forbes_url"], reason="URL이 고유 식별자입니다.", evidence_ids=["forbes_metadata.json#forbes_url"]),
    proposal("name", ["company"], "clean_text", params={"remove_suffixes": ["Ltd", "Inc", "Corp"]}),
    proposal("country", ["region"], "passthrough"),
    proposal("industry", ["business_segment"], "passthrough"),
    proposal("assets", ["asset_value"], "scale", params={"factor": 1e9, "cast_to": "integer"}),
]
VALUE_MAP = {"United States of America": "United States", "Taiwan, Province of China[a]": "Taiwan",
             "Major Banks": "Banks", "Regional Banks": "Banks",
             "Computer Hardware": "Technology Hardware Storage & Peripherals"}


class FakeOpenAI:
    """요청 종류(response_format 이름, tools 유무)에 따라 정해진 응답을 돌려준다."""

    def __init__(self):
        self.calls, self.chat_turn = [], 0

    def __call__(self, payload, timeout):
        self.calls.append(payload)
        name = payload.get("response_format", {}).get("json_schema", {}).get("name")
        if name == "airesult":
            return {"content": json.dumps({"rules": AI_RULES})}
        if name == "aivaluetable":
            values = json.loads(payload["messages"][1]["content"])["values"]
            return {"content": json.dumps({"pairs": [{"source": v, "target": VALUE_MAP.get(v)} for v in values]})}
        if payload.get("tools"):
            self.chat_turn += 1
            if self.chat_turn == 1:
                args = {"rule_id": "f0.name", "patch": {"params": {"remove_suffixes": ["Ltd", "Inc", "Corp", "Bank"]}},
                        "explanation": "Bank 접미사도 제거합니다."}
                return {"content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {
                    "name": "propose_rule_change", "arguments": json.dumps(args)}}]}
            return {"content": "수정안을 만들었습니다."}
        raise AssertionError("예상하지 못한 요청")


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.fake = FakeOpenAI()
        self.enterContext(patch("backend.llm.openai_settings", return_value=("test", "fake-model")))
        self.enterContext(patch("backend.llm._post", side_effect=self.fake))
        refs = [{"name": "forbes_metadata.json", "text": json.dumps(META)},
                {"name": "countries.csv", "text": COUNTRIES}, {"name": "industries.csv", "text": INDUSTRIES}]
        self.session = workflow.create([{"name": "forbes.csv", "text": CSV}], SCHEMA, refs, folder=self.tmp / "s")

    def test_full_flow(self):
        s = self.session
        rules = {r.target: r for r in s.rules()}
        # 정의서는 billion USD라고 하지만 ×1e9 하면 최댓값을 넘으므로 실행 전에 묻는다.
        self.assertEqual(rules["assets"].status, "NEEDS_CONFIRMATION")
        self.assertIn("billion USD", rules["assets"].question.text)
        self.assertEqual(rules["country"].transform, "lookup")
        self.assertEqual(rules["country"].params.table["United States of America"], "United States")
        self.assertTrue(any(e.ref == "forbes_metadata.json#forbes_url" for e in rules["id"].evidence))
        # LLM에 원본 전체 행이 아닌 프로파일·샘플만 보냈는지
        sent = json.loads(self.fake.calls[0]["messages"][1]["content"])
        self.assertNotIn("rows", sent)

        with self.assertRaises(ValueError):
            workflow.approve(s, "f0.assets")  # 질문에 답하기 전에는 승인 불가
        workflow.answer(s, "f0.assets", 0, None)  # "값이 이미 US$입니다 (×1)"
        self.assertEqual(s.rule("f0.assets").status, "READY")
        self.assertEqual(s.rule("f0.assets").params.factor, 1)
        self.assertEqual(s.rule("f0.assets").version, 2)

        self.assertEqual(workflow.approve_ready(s), 5)
        run = workflow.execute(s)
        with (s.folder / "output" / "forbes_standardized.csv").open(encoding="utf-8") as handle:
            out = list(csv.DictReader(handle))
        self.assertEqual([o["name"] for o in out], ["ICBC", "Acer", "X"])
        self.assertEqual([o["country"] for o in out], ["China", "Taiwan", "United States"])
        self.assertEqual(out[0]["assets"], "3124900000000")
        self.assertEqual(out[1]["industry"], "Technology Hardware Storage & Peripherals")
        summary = run["summary"]
        self.assertEqual((summary["row_preservation"], summary["constraint_violation_rate"]), (1.0, 0.0))
        self.assertEqual(summary["traceability"], 1.0)
        self.assertTrue((s.folder / "output" / "report.md").exists())

        # Agent: 수정안은 승인 전까지 적용되지 않는다.
        result = agent.chat(s, "name에서 Bank도 지워줘")
        self.assertEqual(len(result["proposals"]), 1)
        self.assertNotIn("Bank", s.rule("f0.name").params.remove_suffixes)
        agent.accept_proposal(s, result["proposals"][0]["id"], True)
        self.assertIn("Bank", s.rule("f0.name").params.remove_suffixes)
        self.assertEqual(s.rule("f0.name").status, "READY")  # 수정되면 다시 승인해야 한다
        self.assertIsNone(s.data["run"])  # 이전 실행 결과는 무효

        workflow.approve(s, "f0.name")
        workflow.execute(s)
        workflow.finalize(s)
        path, _, _ = workflow.download_path(s, "rules", None)
        self.assertIn("answer-1", path.read_text(encoding="utf-8"))

    def test_cannot_change_target_schema(self):
        with self.assertRaises(ValueError):
            workflow.edit(self.session, "f0.name", {"target": "nickname"})
        with self.assertRaises(ValueError):
            workflow.edit(self.session, "f0.name", {"sources": ["missing_column"]})


if __name__ == "__main__":
    unittest.main()
