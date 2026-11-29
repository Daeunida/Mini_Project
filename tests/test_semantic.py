"""이름이 같아도 뜻이 다를 수 있는 경우(의미 검사)와 테마 지식 벡터 DB를 확인한다. OpenAI는 쓰지 않는다."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import themes, workflow
from backend.vectors import VectorStore, cosine, local_vector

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
        self.enterContext(patch("backend.themes.WORKSPACE", self.tmp))
        themes._stores.clear()

    def create(self, csv_text, refs=(), theme=None, schema=SCHEMA, name="a.csv"):
        return workflow.create([{"name": name, "text": csv_text}], None if theme else schema, list(refs),
                               theme=theme, folder=self.tmp / f"s{len(list(self.tmp.iterdir()))}")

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

    def test_definition_points_to_other_target(self):
        meta = {"variableMeasured": [{"name": "id", "description": "Company name as listed by Forbes"}]}
        s = self.create("id,name\nAcme,Acme\nBeta,Beta\n", [{"name": "a_metadata.json", "text": json.dumps(meta)}])
        rule = next(r for r in s.rules() if r.target == "id")
        self.assertEqual(rule.question.kind, "meaning")
        self.assertIn("'name'", rule.question.text)

    def test_weak_rules_skip_bulk_approval(self):
        s = self.create("id,name\n1,Acme\n2,Beta\n")
        self.assertTrue(all(r.strength == "weak" for r in s.rules() if r.sources))
        self.assertEqual(workflow.approve_ready(s), 0)
        rid = next(r.id for r in s.rules() if r.target == "name")
        workflow.approve(s, rid)  # 하나씩은 승인할 수 있다
        self.assertEqual(s.rule(rid).status, "APPROVED")

    def test_local_vectors(self):
        a, b, c = local_vector("원본 컬럼 prod_title 샘플: Halo"), local_vector("prod_title Halo 3"), local_vector("price")
        self.assertGreater(cosine(a, b), cosine(a, c))
        store = VectorStore(self.tmp / "v.json")
        store.upsert("x", "glossary", "hw = hardware platform", {})
        self.assertEqual(store.search(["hw"], k=1)[0][0][1]["id"], "x")

    def test_theme_loads_schema_and_reuses_approved_rules(self):
        if not (themes.DATA_DIR / "games" / "medium").exists():
            self.skipTest("Games 테마 데이터가 없습니다.")
        csv_text = "id,prod_title,hw\n1,Halo,X360\n2,Zelda,Wii\n3,Mario,Wii\n"
        s = self.create(csv_text, theme="games/medium", name="sales.csv")
        self.assertIn("genres", s.schema["properties"])
        self.assertTrue(any(r["name"].endswith("Taxonomy.csv") for r in s.data["references"]))
        rules = {r.target: r for r in s.rules()}
        workflow.edit(s, rules["name"].id, {"sources": ["prod_title"], "transform": "passthrough"}, "prod_title은 게임명")
        workflow.approve(s, rules["name"].id)
        workflow.execute(s)
        self.assertGreaterEqual(workflow.finalize(s)["learned"], 1)

        again = self.create(csv_text, theme="games/medium", name="sales.csv")
        reused = next(r for r in again.rules() if r.target == "name")
        self.assertEqual(reused.sources, ["prod_title"])
        self.assertEqual(reused.strength, "strong")
        self.assertNotEqual(reused.status, "APPROVED")  # 재사용해도 다시 승인해야 한다
        self.assertTrue(any(e.ref.startswith("theme:games#") for e in reused.evidence))

    def test_gold_mapping_csv_rejected(self):
        with self.assertRaises(ValueError):
            self.create("id\n1\n", [{"name": "sm_mapping.csv", "text": "source_column,target_column\n"}])


if __name__ == "__main__":
    unittest.main()
