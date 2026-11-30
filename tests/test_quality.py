"""데이터 품질: 단위 자동 판단, 이상치 질문, 빈 값 통계·채우기."""
import json
import unittest

from backend.engine import apply_cell
from backend.knowledge import KnowledgeBase, chunk_document
from backend.rules import Params, Rule, assess
from backend.semantic import detect_outliers, missing_stats, value_check

ASSETS = {"type": "integer", "description": "Total assets in US$", "minimum": 0, "maximum": 4_000_000_000_000,
          "examples": [3730000123, 5000000000]}
VALUES = [str(1_000_000_000 * (i % 40 + 1)) for i in range(120)] + ["8", "2.8", "196000000000000", ""]
ROWS = [{"assets_val": v, "org": f"Co{i}"} for i, v in enumerate(VALUES)]
PROFILE = {"columns": {"assets_val": {"min": 2.8, "max": 1.96e14, "median": 20_000_000_000}}}
META = json.dumps({"name": "x", "variableMeasured": [{"name": "assets_val", "description": "assets", "unitText": "billion USD"}]})


def rule(**params):
    return Rule(id="r", file="x.csv", target="assets", candidates=["assets_val"], sources=["assets_val"],
                transform="cast", params=Params(cast_to="integer", **params), status="READY")


class QualityTest(unittest.TestCase):
    def test_unit_is_decided_from_data_not_conflicting_metadata(self):
        kb = KnowledgeBase(chunk_document("x_metadata.json", META, {"x"}))
        r = assess(rule(), ASSETS, PROFILE, kb, "x", ROWS)
        self.assertEqual((r.status, r.transform, r.params.factor), ("READY", "cast", None))   # metadata 'billion'을 따르지 않음
        self.assertIn("따르지 않았습니다", r.data_notes[0])

    def test_factor_changes_only_when_whole_column_is_far_off(self):
        billions = {"columns": {"assets_val": {"min": 1, "max": 900, "median": 5}}}          # 십억 단위로 적힌 컬럼
        r = assess(rule(), ASSETS, billions, None, "x", [{"assets_val": "5"}])
        self.assertEqual((r.transform, r.params.factor), ("scale", 1e9))
        nearby = {"columns": {"assets_val": {"min": 1e6, "max": 9e10, "median": 3.2e8}}}     # 규모 차이일 뿐 (×1)
        self.assertEqual(assess(rule(), ASSETS, nearby, None, "x", [{"assets_val": "1"}]).transform, "cast")

    def test_only_outliers_are_asked_with_their_rows(self):
        r = rule()
        detect_outliers(r, ASSETS, ROWS, None, "org")
        kinds = {o["value"]: o["kind"] for o in r.outliers}
        self.assertEqual(kinds, {"8": "small", "2.8": "small", "196000000000000": "large"})
        self.assertEqual((r.status, r.question.kind), ("NEEDS_CONFIRMATION", "outlier"))
        fix = next(o for o in r.question.options if "×1,000,000,000" in o.label)
        self.assertEqual(fix.patch["params"]["overrides"], {"8": "8000000000", "2.8": "2800000000", "196000000000000": None})

    def test_overrides_and_fill_are_applied(self):
        r = rule(overrides={"8": "8000000000", "196000000000000": None}, fill_value="20000000000")
        self.assertEqual(apply_cell(r, {"assets_val": "8"}, None), ("8000000000", "overridden"))
        self.assertEqual(apply_cell(r, {"assets_val": "196000000000000"}, None), ("", "overridden"))
        self.assertEqual(apply_cell(r, {"assets_val": ""}, None), ("20000000000", "filled"))

    def test_handled_outliers_are_not_counted_as_failures(self):
        self.assertLess(value_check(rule(), ASSETS, ROWS, None)["pass_rate"], 1.0)   # 최댓값 초과 값이 있으면 위반
        r = rule(overrides={"196000000000000": None})                   # 그 값을 '빈칸'으로 처리하면
        check = value_check(r, ASSETS, ROWS, None)
        self.assertEqual((check["kept"], check["pass_rate"]), (1, 1.0))  # 검사에서 빠지고 실패로 세지 않는다

    def test_missing_stats(self):
        stats = missing_stats(rule(), ASSETS, ROWS, None)
        self.assertEqual(stats["count"], 1)
        self.assertTrue(stats["fillable"])
        self.assertEqual(stats["median"], "20000000000")
        self.assertIsNone(missing_stats(Rule(id="i", file="x.csv", target="id", sources=["org"], transform="passthrough"),
                                        {"type": "string"}, [{"org": "a"}], None))


if __name__ == "__main__":
    unittest.main()
