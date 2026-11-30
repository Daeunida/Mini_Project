import json
import unittest

from backend.engine import CellError, apply_cell, clean_text, parse_list
from backend.knowledge import KnowledgeBase, Taxonomy, check_reference, chunk_document, load_taxonomies, unit_scale
from backend.mapping import suggest
from backend.profiling import profile_csv
from backend.rules import Params, Rule
from backend.validation import check_value


class ProfilingTest(unittest.TestCase):
    def test_profile_preserves_ids_and_quotes(self):
        profile = profile_csv('﻿ID,city\n001,"Seoul, KR"\n002,\n')
        self.assertEqual(profile["rows"], 2)
        self.assertEqual(profile["columns"]["ID"]["samples"], ["001", "002"])
        city = profile["columns"]["city"]
        self.assertEqual((city["missing"], city["samples"], city["missing_rate"]), (1, ["Seoul, KR"], 0.5))

    def test_numeric_stats(self):
        column = profile_csv("v\n10\n2.5\n30\n")["columns"]["v"]
        self.assertEqual((column["type"], column["min"], column["max"], column["median"]), ("number", 2.5, 30, 10))

    def test_ragged_row(self):
        with self.assertRaises(ValueError):
            profile_csv("a,b\n1\n")


class MappingTest(unittest.TestCase):
    def test_mapping_review_states(self):
        schema = {"properties": {"user_id": {}, "city": {}, "industry": {}}}
        result = suggest({"UserID": {}, "user_id": {}, "City": {}}, schema)
        self.assertEqual([r["status"] for r in result], ["CONFLICT", "READY", "UNMAPPED"])

    def test_definition_document_match(self):
        meta = {"variableMeasured": [{"name": "total_assets_val", "description": "Total assets of the company",
                                      "unitText": "monetary amount"}]}
        kb = KnowledgeBase(chunk_document("dbpedia_metadata.json", json.dumps(meta), {"dbpedia"}))
        schema = {"properties": {"assets": {"description": "Total assets of the company in US$."}}}
        result = suggest({"total_assets_val": {}}, schema, kb, "dbpedia")
        self.assertEqual(result[0]["candidates"], ["total_assets_val"])


class KnowledgeTest(unittest.TestCase):
    def test_gold_files_rejected(self):
        with self.assertRaises(ValueError):
            check_reference("sm_mapping_gold.json", "{}")
        with self.assertRaises(ValueError):
            check_reference("answers.csv", "source,expected_value\na,b\n")

    def test_search_filters_other_sources(self):
        chunks = chunk_document("forbes_metadata.json", json.dumps(
            {"variableMeasured": [{"name": "asset_value", "description": "Total assets", "unitText": "billion USD"}]}),
            {"forbes", "dbpedia"})
        kb = KnowledgeBase(chunks)
        self.assertEqual(kb.search("assets", dataset="dbpedia"), [])
        self.assertEqual(kb.search("assets", dataset="forbes")[0].unit, "billion USD")
        self.assertEqual(unit_scale("billion USD"), 1e9)

    def test_taxonomy_alias(self):
        tax = Taxonomy("c.csv", "Code,Name,Short\nUS,United States,US\n", "Name", ["Short"])
        self.assertEqual(tax.resolve("us"), "United States")
        self.assertEqual(tax.resolve("United States[a]"), "United States")

    def test_genre_taxonomy_uses_only_unambiguous_parent_genres(self):
        filename = "Video_Game_Genres_Taxonomy.csv"
        schema = {"properties": {"genres": {"x-pydi-taxonomy": filename,
                                            "x-pydi-taxonomy-column": "Genre Name"}}}
        text = ("Genre Code,Genre Name,Subgenre Code,Subgenre Name,Sub-Subgenre Code,Sub-Subgenre Name\n"
                "10,Action,1010,Shooter,101010,First-Person Shooter\n"
                "10,Action,1010,Shooter,101020,Third-Person Shooter\n"
                "10,Action,1020,Fighting,102010,Crossover\n20,Sports,2010,Team Sports,201010,Crossover\n")
        taxonomies, _ = load_taxonomies(schema, {filename: text})
        genre = taxonomies["genres"]
        self.assertEqual(genre.resolve("Shooter"), "Action")
        self.assertEqual(genre.resolve("First-Person Shooter"), "Action")
        self.assertIsNone(genre.resolve("Crossover"))
        self.assertIn("crossover", genre.ambiguous_keys)

    def test_taxonomy_uses_row_codes_labels_and_child_groups_across_domains(self):
        industry = Taxonomy("industry.csv", "Industry Code,Industry Name,Sub-Industry Code,Sub-Industry Name\n"
                            "10,Energy,1010,Oil Services\n", "Industry Name")
        rating = Taxonomy("rating.csv", "Rating Code,Rating Name,Minimum Age\n"
                          "M,Mature 17+,17\n", "Rating Code")
        self.assertEqual(industry.resolve("1010"), "Energy")
        self.assertEqual(industry.resolve("Oil Services"), "Energy")
        self.assertEqual(rating.resolve("Mature 17+"), "M")
        self.assertIsNone(rating.resolve("17"))


class EngineTest(unittest.TestCase):
    def rule(self, transform, **params):
        return Rule(id="f0.x", file="a.csv", target="x", sources=["v"], transform=transform, params=Params(**params))

    def test_scale_and_rounding(self):
        self.assertEqual(apply_cell(self.rule("scale", factor=1000, cast_to="integer"), {"v": "2.5"}, None),
                         ("2500", None))
        self.assertEqual(apply_cell(self.rule("scale", factor=1, cast_to="integer"), {"v": "2.5"}, None),
                         ("2", "rounded"))
        for value in ("NaN", "Infinity", "-Infinity"):
            with self.assertRaises(CellError):
                apply_cell(self.rule("cast", cast_to="number"), {"v": value}, None)

    def test_date_and_text(self):
        self.assertEqual(apply_cell(self.rule("date_format"), {"v": "January 01, 1937"}, None)[0], "1937-01-01")
        self.assertEqual(clean_text("CIT Group Inc (DEL)", Params(remove_suffixes=["Inc"], remove_parenthetical=True)),
                         "CIT Group")
        self.assertEqual(parse_list("['Ann Lee', 'Bo Kim']", "auto"), ["Ann Lee", "Bo Kim"])

    def test_lookup_table_then_taxonomy(self):
        tax = Taxonomy("c.csv", "Name\nTaiwan\nUnited States\n", "Name")
        rule = self.rule("lookup", strip_footnotes=True, on_missing="keep",
                         table={"United States of America": "United States"})
        self.assertEqual(apply_cell(rule, {"v": "United States of America"}, tax)[0], "United States")
        self.assertEqual(apply_cell(rule, {"v": "Taiwan[a]"}, tax)[0], "Taiwan")
        self.assertEqual(apply_cell(rule, {"v": "Atlantis"}, tax), ("Atlantis", "unmatched"))

    def test_schema_alias_resolves_previously_unmatched_esrb_code(self):
        schema = {"properties": {"ESRB": {"x-pydi-taxonomy": "ratings.csv",
                                          "x-pydi-taxonomy-column": "Rating Code",
                                          "x-pydi-taxonomy-aliases": {"K-A": "E"}}}}
        taxonomies, _ = load_taxonomies(schema, {"ratings.csv": "Rating Code\nE\nM\n"})
        for origin, expected in (("fuzzy", ("E", None)), ("user", ("K-A", "unmatched"))):
            rule = self.rule("lookup", on_missing="keep", table={"K-A": None},
                             table_origin={"K-A": origin})
            self.assertEqual(apply_cell(rule, {"v": "K-A"}, taxonomies["ESRB"]), expected)
        wrong_guess = self.rule("lookup", table={"K-A": "M"}, table_origin={"K-A": "fuzzy"})
        self.assertEqual(apply_cell(wrong_guess, {"v": "k-a"}, taxonomies["ESRB"]), ("E", None))


class ValidationTest(unittest.TestCase):
    def test_constraints(self):
        definition = {"type": "string", "format": "date", "pattern": "^[0-9]{4}-[0-9]{2}-[0-9]{2}$",
                      "x-pydi-consistency": {"rule": "date_range", "minimumDate": "1700-01-01",
                                             "maximumDate": "2016-12-31"}}
        self.assertIsNone(check_value("1999-01-01", definition, None))
        self.assertIn("허용 기간", check_value("2020-01-01", definition, None))
        self.assertIn("최댓값", check_value("5", {"type": "integer", "maximum": 4}, None))
        for value in ("NaN", "Infinity", "-Infinity"):
            self.assertIsNotNone(check_value(value, {"type": "number"}, None))


if __name__ == "__main__":
    unittest.main()
