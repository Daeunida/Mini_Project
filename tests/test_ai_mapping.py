"""AI 경로 테스트. 실제 OpenAI를 호출하지 않고 응답을 흉내 낸다."""
import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from backend.main import AnalysisInput, analyze


def ai_message(rules):
    return {"content": json.dumps({"rules": rules})}


def proposal(target, sources, transform="passthrough", **extra):
    params = {"cast_to": None, "factor": None, "input_formats": None, "separator": None,
              "remove_suffixes": None, "remove_parenthetical": None, "lookup_pairs": None}
    params.update(extra.pop("params", {}))
    item = {"target": target, "sources": sources, "transform": transform, "params": params, "source_unit": None,
            "target_unit": None, "reason": "정의가 국가 코드를 지정합니다.", "evidence_ids": [],
            "needs_confirmation": False, "question": None, "answer_options": []}
    item.update(extra)
    return item


class MappingFlowTest(unittest.TestCase):
    request = AnalysisInput(csv_text="city,country_code\nParis,FR\n",
                            target_schema={"properties": {"city": {"description": "Use country_code."}}})

    def setUp(self):
        self.config = self.enterContext(patch("backend.config.dotenv_values", return_value={}))

    def test_env_file_key_takes_priority(self):
        from backend.config import openai_settings
        self.config.return_value = {"OPENAI_API_KEY": "file-test"}
        with patch.dict("os.environ", {"OPENAI_API_KEY": "shell-test"}):
            self.assertEqual(openai_settings()[0], "file-test")

    @patch.dict("os.environ", {"OPENAI_API_KEY": ""})
    def test_local_description_before_name(self):
        result = analyze(self.request)
        self.assertEqual(result["mapping"][0]["candidates"], ["country_code"])
        self.assertIn("로컬", result["method"])

    def run_model(self, names):
        body = {"choices": [{"message": ai_message([proposal("city", names)])}]}
        with patch.dict("os.environ", {"OPENAI_API_KEY": "test"}), patch(
                "backend.llm.urlopen", return_value=io.BytesIO(json.dumps(body).encode())) as call:
            result = analyze(self.request)
            sent = json.loads(call.call_args.args[0].data)
            context = json.loads(sent["messages"][1]["content"])
            self.assertEqual(context["targets"]["city"]["description"], "Use country_code.")
            self.assertEqual(context["columns"]["country_code"]["samples"], ["FR"])
            self.assertTrue(sent["response_format"]["json_schema"]["strict"])
            return result

    def test_model_candidate(self):
        self.assertTrue(self.run_model(["country_code"])["method"].startswith("OpenAI"))

    def test_unknown_column_uses_local(self):
        result = self.run_model(["unknown"])
        self.assertIn("AI 응답 검증 실패", result["method"])
        self.assertEqual(result["mapping"][0]["candidates"], ["country_code"])

    def test_quota_error_is_reported(self):
        error = HTTPError("u", 429, "x", {}, io.BytesIO(b'{"error": {"code": "insufficient_quota"}}'))
        with patch.dict("os.environ", {"OPENAI_API_KEY": "test"}), patch("backend.llm.urlopen", side_effect=error):
            self.assertIn("insufficient_quota", analyze(self.request)["method"])


if __name__ == "__main__":
    unittest.main()
