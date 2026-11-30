"""STEP 03 규칙 검토 로직(yejin)을 통합 버전 흐름(업로드 → 매핑 시작)으로 확인한다. OpenAI는 쓰지 않는다."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import themes, workflow
from backend.vectors import LOCAL, VectorStore
from tests.test_ai_mapping import proposal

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
        self.enterContext(patch("backend.themes.WORKSPACE", self.tmp))   # Games base metadata 벡터 DB를 임시 폴더에
        themes._stores.clear()

    def create(self, csv_text, refs=(), schema=SCHEMA, name="a.csv"):
        session = workflow.create([{"name": name, "text": csv_text}], schema, list(refs),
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

    def test_service_run_rejects_pending_approval_across_files(self):
        from fastapi import HTTPException
        from backend.main import run_session

        schema = {"properties": {"id": {"type": "string"}, "name": {"type": "string"}}}
        files = [{"name": filename, "text": "id\n1\n"} for filename in ("one.csv", "two.csv")]
        session = workflow.create(files, schema, [], use_ai=False, folder=self.tmp / "approval")
        workflow.start_mapping(session)
        workflow.approve(session, "f0.id")
        self.assertEqual(session.public()["run_readiness"], {"ready": False, "pending": 1})
        with self.assertRaises(HTTPException) as error:
            run_session(session.id)
        self.assertEqual(error.exception.status_code, 422)
        self.assertIsNone(session.data["run"])
        workflow.approve(session, "f1.id")
        self.assertTrue(run_session(session.id)["run_readiness"]["ready"])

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


    def test_definition_points_to_other_target(self):
        meta = {"variableMeasured": [{"name": "id", "description": "Company name as listed by Forbes"}]}
        s = self.create("id,name\nAcme,Acme\nBeta,Beta\n", [{"name": "a_metadata.json", "text": json.dumps(meta)}])
        rule = next(r for r in s.rules() if r.target == "id")
        self.assertEqual(rule.question.kind, "meaning")
        self.assertIn("'name'", rule.question.text)


    def test_games_base_indexes_source_definitions_and_cites_them(self):
        csv_text = "mc_id,game_title,press_rating,player_rating\n1,Halo,90,8.5\n2,Zelda,96,9.2\n"
        reference = "metacritic_metadata.json#press_rating"

        def suggest_rules(instructions, payload, response_model):
            document_ids = {item["id"] for item in payload["documents"]}
            self.assertIn(reference, document_ids)
            self.assertFalse(any(doc.startswith(("sales_metadata.json", "dbpedia_metadata.json"))
                                 for doc in document_ids))
            return response_model.model_validate({"rules": [
                proposal(target, ["press_rating"], "cast", evidence_ids=[reference])
                if target == "criticScore" else proposal(target, [])
                for target in payload["targets"]
            ]})

        with (patch("backend.llm.available", return_value=True),
              patch("backend.vectors.current_embedder", return_value=LOCAL),
              patch("backend.llm.structured", side_effect=suggest_rules)):
            schema = json.loads((themes.schema_dir("games/base") / "target_schema.json").read_text())
            session = self.create(csv_text, schema=schema, name="metacritic.csv")
        db = VectorStore(self.tmp / "themes" / "games-base-definitions.json")
        self.assertEqual({entry["meta"]["doc"] for entry in db.entries}, {
            "dbpedia_metadata.json", "metacritic_metadata.json", "sales_metadata.json",
        })
        self.assertTrue(all(entry["vectors"] for entry in db.entries))
        self.assertIsNone(session.kb.column_doc("metacritic", "press_score"))
        self.assertIn("벡터 Source file metadata", session.data["files"][0]["method"])
        rule = next(rule for rule in session.rules() if rule.target == "criticScore")
        self.assertEqual(rule.sources, ["press_rating"])
        self.assertIn(reference, {item.ref for item in rule.evidence})


    def test_uploaded_games_schema_connects_renamed_sales_to_its_definitions(self):
        schema = json.loads((themes.schema_dir("games/base") / "target_schema.json").read_text())
        csv_text = ("rec_id,prod_title,launch_dt,studio,dist,hw,genre,press_score,SCORE,age_classification,units_sold_mm\n"
                    "1,Halo,2001-11-15,Bungie,Microsoft,Xbox,Action,97,8.0,M,1\n")
        session = self.create(csv_text, schema=schema, name="sales_score_conflict.csv")
        self.assertEqual(session.schema, schema)
        self.assertEqual(session.source_dataset("sales_score_conflict.csv"), "sales")
        self.assertIn("platform", session.taxonomies)
        publisher = next(rule for rule in session.rules() if rule.target == "publisher")
        self.assertEqual(publisher.sources, ["dist"])
        self.assertIn("sales_metadata.json#dist", {item.ref for item in publisher.evidence})


    def test_sales_metadata_distinguishes_scores_and_maps_abbreviated_headers(self):
        base = themes.schema_dir("games/base")
        schema = json.loads((base / "target_schema.json").read_text())
        source = (base.parent / "data" / "sales.csv").read_text()
        session = self.create(source, schema=schema, name="sales.csv")
        rules = {rule.target: rule.sources for rule in session.rules()}
        self.assertEqual(len(session.data["files"][0]["columns"]), 11)
        for target, expected in {"id": ["rec_id"], "platform": ["hw"], "criticScore": ["press_score"],
                                 "userScore": ["comm_rating"], "series": []}.items():
            self.assertEqual(rules[target], expected)


if __name__ == "__main__":
    unittest.main()
