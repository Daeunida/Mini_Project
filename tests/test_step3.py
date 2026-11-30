"""STEP 03 규칙 검토 로직(yejin)을 통합 버전 흐름(업로드 → 매핑 시작)으로 확인한다. OpenAI는 쓰지 않는다."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import workflow
from backend.config import DATA_DIR
import pathlib
from tests.test_ai_mapping import proposal

GAMES_BASE = DATA_DIR / "games" / "base" / "input" / "schemamatching"

SCHEMA = {"required": ["id"], "properties": {
    "id": {"type": "string", "description": "Identifier of the record."},
    "name": {"type": "string", "description": "Name of the company as listed."},
    "founded": {"type": "string", "format": "date", "description": "Founding date (YYYY-MM-DD).",
                "pattern": "^[0-9]{4}-[0-9]{2}-[0-9]{2}$"},
}}


class SemanticTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("backend.llm.openai_settings", return_value=("", "none")))

    def create(self, csv_text, refs=(), schema=SCHEMA, name="a.csv", ai=False):
        session = workflow.create([{"name": name, "text": csv_text}], schema, list(refs), use_ai=ai,
                                  folder=self.tmp / f"s{len(list(self.tmp.iterdir()))}")
        workflow.start_mapping(session)   # 통합 버전: 규칙은 STEP 03의 '매핑 시작'에서 만든다
        return session

    def test_same_name_but_values_do_not_fit(self):
        # 'founded'라는 이름은 같지만 실제로는 설립자 이름이 들어 있다 → 실행 전에 묻는다.
        rows = "\n".join(f"{i},Co{i},Person {i}" for i in range(10))
        s = self.create("id,name,founded\n" + rows + "\n")
        rule = next(r for r in s.rules() if r.target == "founded")
        self.assertEqual(rule.status, "NEEDS_CONFIRMATION")
        self.assertEqual(rule.question.kind, "meaning")
        self.assertEqual(rule.check["pass_rate"], 0.0)
        workflow.answer(s, rule.id, 1, None)  # 매핑하지 않음
        self.assertEqual(s.rule(rule.id).status, "UNMAPPED")

    def test_weak_rules_skip_bulk_approval(self):
        s = self.create("id,name\n1,Acme\n2,Beta\n")
        self.assertTrue(all(r.strength == "weak" for r in s.rules() if r.sources))
        self.assertEqual(workflow.approve_ready(s), 0)
        rid = next(r.id for r in s.rules() if r.target == "name")
        workflow.approve(s, rid)  # 하나씩은 승인할 수 있다
        self.assertEqual(s.rule(rid).status, "APPROVED")

    def test_shared_score_requires_confirmation_despite_passing_value_checks(self):
        schema = {"properties": {
            "criticScore": {"type": "integer", "description": "Critic score", "maximum": 100},
            "userScore": {"type": "number", "description": "User score", "maximum": 10},
        }}
        session = self.create("SCORE\n8.0\n9.0\n7.0\n6.0\n10.0\n", schema=schema)
        for rule in session.rules():
            self.assertEqual(rule.check["pass_rate"], 1)
            self.assertEqual(rule.status, "CONFLICT")
            self.assertIn("SCORE", rule.question.text)
            with self.assertRaises(ValueError):
                workflow.approve(session, rule.id)

        self.assertEqual(workflow.answer(session, "f0.userScore", 0, None).status, "READY")
        self.assertEqual(workflow.answer(session, "f0.criticScore", 1, None).status, "UNMAPPED")

    def test_gold_mapping_csv_rejected(self):
        with self.assertRaises(ValueError):
            self.create("id\n1\n", [{"name": "sm_mapping.csv", "text": "source_column,target_column\n"}])

    def test_preserved_source_column_copies_unchanged_values_into_exports(self):
        schema = {"properties": {"id": {"type": "string"}}}
        files = [{"name": "sales.csv", "text": "id,units_sold_mm\n1, 03.50 \n"},
                 {"name": "other.csv", "text": "id,extra\n2,z\n"}]
        session = workflow.create(files, schema, [], use_ai=False, folder=self.tmp / "preserve")
        workflow.start_mapping(session)
        with self.assertRaises(ValueError):
            workflow.preserve_source_column(session, "sales.csv", "id", True)
        workflow.preserve_source_column(session, "sales.csv", "units_sold_mm", True)
        self.assertEqual(session.public()["files"][0]["preserved_columns"], ["units_sold_mm"])
        for rule in session.rules():
            workflow.approve(session, rule.id)
        run = workflow.execute(session)
        output = session.folder / "output"
        self.assertEqual((output / "sales_standardized.csv").read_text(), "id,units_sold_mm\n1, 03.50 \n")
        self.assertEqual((output / "combined_standardized.csv").read_text(),
                         "_source,id,units_sold_mm\nsales.csv,1, 03.50 \nother.csv,2,\n")
        self.assertEqual(run["reports"][0]["information_loss"]["excluded_columns"], [])
        self.assertEqual(run["reports"][0]["information_loss"]["preserved_filled"], {"units_sold_mm": 1})
        workflow.preserve_source_column(session, "sales.csv", "units_sold_mm", False)
        self.assertIsNone(session.data["run"])
        with self.assertRaises(KeyError):
            workflow.download_path(session, "combined", None)

    def test_service_run_applies_mapped_rules_without_approval(self):
        from backend.main import run_session

        schema = {"properties": {"id": {"type": "string"}, "name": {"type": "string"}}}
        files = [{"name": filename, "text": "id\n1\n"} for filename in ("one.csv", "two.csv")]
        session = workflow.create(files, schema, [], use_ai=False, folder=self.tmp / "approval")
        workflow.start_mapping(session)
        self.assertTrue(session.public()["run_readiness"]["ready"])          # 승인하지 않아도 4번으로 갈 수 있다
        result = run_session(session.id)
        self.assertEqual(result["run"]["summary"]["held"], 0)
        with (session.folder / "output" / "two_standardized.csv").open(encoding="utf-8") as handle:
            self.assertIn("1", handle.read())                                 # 승인하지 않은 파일의 규칙도 적용됐다

    def test_edits_made_in_step3_are_applied_in_step4(self):
        from backend.main import run_session

        schema = {"properties": {"id": {"type": "string"}}}
        session = workflow.create([{"name": "a.csv", "text": "id,note\n1,a\n,b\n3,c\n"}], schema, [], use_ai=False,
                                  folder=self.tmp / "edits")
        workflow.start_mapping(session)
        workflow.edit(session, "f0.id", {"params": {"fill_missing": "value", "fill_value": "0"}}, "빈 값: 0으로 채움")
        run_session(session.id)                                            # 수정 후 승인하지 않아도
        with (session.folder / "output" / "a_standardized.csv").open(encoding="utf-8") as handle:
            self.assertEqual([line.split(",")[0] for line in handle.read().split()[1:]], ["1", "0", "3"])   # 수정 내용이 반영된다

    def test_unresolved_standard_values_hold_approval_until_user_reviews_them(self):
        definition = {"type": "string", "x-pydi-taxonomy": "ratings.csv",
                      "x-pydi-taxonomy-column": "Rating Code"}
        refs = [{"name": "ratings.csv", "text": "Rating Code\nE\nM\n"}]
        source = "rating\nE\nUnknown A\nUnknown B\n"
        session = self.create(source, refs, schema={"properties": {"rating": definition}})
        rid = "f0.rating"
        self.assertEqual(session.rule(rid).question.kind, "standard_values")
        with self.assertRaises(ValueError):
            workflow.approve(session, rid)
        with self.assertRaises(ValueError):
            workflow.edit(session, rid, {"params": {"table": {"Unknown A": "invalid"}}})
        self.assertEqual(workflow.edit(session, rid, {"params": {"table": {"Unknown A": "E"}}}).status,
                         "NEEDS_CONFIRMATION")
        self.assertEqual(workflow.edit(session, rid, {"params": {"table": {"Unknown B": "M"}}}).status, "READY")
        self.assertEqual(workflow.approve(session, rid).status, "APPROVED")

        open_schema = {"properties": {"rating": {**definition, "x-pydi-taxonomy-exhaustive": False}}}
        open_session = self.create(source, refs, schema=open_schema)
        self.assertEqual(workflow.answer(open_session, rid, 0, None).status, "READY")
        self.assertEqual(workflow.rule_preview(open_session, rid)[1]["after"], "Unknown A")

    def test_approved_column_with_missing_required_values_is_not_fully_verified(self):
        session = self.create("id,name\n1,Halo\n2,\n", schema={
            "properties": {"id": {"type": "string"}, "name": {"type": "string"}}, "required": ["name"],
        })
        for rule in session.rules():
            workflow.approve(session, rule.id)
        summary = workflow.execute(session, require_approval=True)["summary"]
        self.assertEqual(summary["required_missing"], 1)
        self.assertFalse(summary["fully_verified"])

    def test_uploaded_metadata_is_sent_to_llm_and_cited(self):
        base = GAMES_BASE
        schema = json.loads((base / "target_schema.json").read_text())
        meta = {"name": "metacritic_metadata.json", "text": (base.parent / "data" / "metacritic_metadata.json").read_text()}
        csv_text = "mc_id,game_title,press_rating,player_rating\n1,Halo,90,8.5\n2,Zelda,96,9.2\n"
        reference = "metacritic_metadata.json#press_rating"

        def suggest_rules(instructions, payload, response_model):
            self.assertIn(reference, {item["id"] for item in payload["documents"]})   # 업로드한 metadata를 LLM에 보낸다
            return response_model.model_validate({"rules": [
                proposal(target, ["press_rating"], "cast", evidence_ids=[reference])
                if target == "criticScore" else proposal(target, [])
                for target in payload["targets"]]})

        with (patch("backend.llm.available", return_value=True), patch("backend.llm.structured", side_effect=suggest_rules)):
            session = self.create(csv_text, [meta], schema=schema, name="metacritic.csv", ai=True)
        rule = next(rule for rule in session.rules() if rule.target == "criticScore")
        self.assertEqual(rule.sources, ["press_rating"])
        self.assertEqual([e.ref for e in rule.evidence], [reference])           # LLM이 인용한 조각만 근거

    def test_games_schema_is_treated_like_any_other_upload(self):
        schema = json.loads((GAMES_BASE / "target_schema.json").read_text())
        session = self.create("rec_id,hw\n1,Wii\n", schema=schema, name="sales.csv")
        self.assertEqual(session.data["chunks"], [])           # metadata를 올리지 않으면 검색할 것도 없다
        self.assertEqual(session.taxonomies, {})                 # Taxonomy도 자동으로 붙지 않는다

    def test_sales_metadata_distinguishes_scores_and_maps_abbreviated_headers(self):
        base = GAMES_BASE
        schema = json.loads((base / "target_schema.json").read_text())
        source = (base.parent / "data" / "sales.csv").read_text()
        meta = {"name": "sales_metadata.json", "text": (base.parent / "data" / "sales_metadata.json").read_text()}
        session = self.create(source, [meta], schema=schema, name="sales.csv")   # metadata를 직접 올린 경우
        rules = {rule.target: rule.sources for rule in session.rules()}
        self.assertEqual(len(session.data["files"][0]["columns"]), 11)
        for target, expected in {"id": ["rec_id"], "platform": ["hw"], "criticScore": ["press_score"],
                                 "userScore": ["comm_rating"], "series": []}.items():
            self.assertEqual(rules[target], expected)


if __name__ == "__main__":
    unittest.main()
