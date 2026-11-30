"""retrieve(): 이름이 같은 metadata 설명만 바로 가져온다. 없으면 경고 목록에 오른다."""
import json
import unittest
from unittest.mock import patch

from backend.ai_mapping import missing_metadata, retrieve
from backend.knowledge import KnowledgeBase, chunk_document

META = json.dumps({"name": "forbes", "description": "Forbes companies", "variableMeasured": [
    {"name": "company", "description": "Company name"},
    {"name": "asset_value", "description": "Total assets", "unitText": "billion USD"},
    {"name": "region", "description": "Country of headquarters"},
]})


def profile(*columns):
    return {"columns": {name: {"samples": samples} for name, samples in columns}}


class RetrieveTest(unittest.TestCase):
    def setUp(self):
        self.kb = KnowledgeBase(chunk_document("forbes_metadata.json", META, {"forbes"}))

    def test_same_name_is_used_directly_without_bm25(self):
        with patch.object(KnowledgeBase, "search", side_effect=AssertionError("BM25 호출됨")):
            docs = retrieve(self.kb, "forbes", profile(("company", ["Apple"]), ("asset_value", ["12.5"])))
        self.assertEqual([d.id for d in docs], ["forbes_metadata.json#dataset", "forbes_metadata.json#company",
                                                "forbes_metadata.json#asset_value"])

    def test_column_without_same_name_is_not_searched_but_reported(self):
        cols = profile(("company", ["Apple"]), ("hq_country", ["headquarters", "USA"]))
        with patch.object(KnowledgeBase, "search", side_effect=AssertionError("BM25 호출됨")):
            docs = retrieve(self.kb, "forbes", cols)
        self.assertEqual([d.id for d in docs], ["forbes_metadata.json#dataset", "forbes_metadata.json#company"])
        self.assertEqual(missing_metadata(self.kb, "forbes", cols), ["hq_country"])

    def test_no_warning_when_this_file_has_no_metadata(self):
        self.assertEqual(missing_metadata(self.kb, "dbpedia", profile(("org_name", ["Apple"]))), [])
        self.assertEqual(missing_metadata(None, "forbes", profile(("x", []))), [])


if __name__ == "__main__":
    unittest.main()
