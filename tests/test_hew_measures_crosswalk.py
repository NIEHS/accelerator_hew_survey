import unittest

from accelerator_hew_survey.hew_measures_crosswalk import HEWMeasuresTermMapper


class TestHEWMeasuresTermMapper(unittest.TestCase):
    def setUp(self):
        self.mapper = HEWMeasuresTermMapper()

    def test_match_returns_term_for_exact_title(self):
        term = self.mapper.match("exposure", "Drought")
        self.assertIsNotNone(term)
        self.assertTrue(term.identifier.startswith("HEWM:"))
        self.assertEqual("Drought", term.title)

    def test_match_is_case_and_punctuation_insensitive(self):
        term = self.mapper.match("health_impact", "asthma")
        self.assertIsNotNone(term)

    def test_match_respects_category_filter(self):
        self.assertIsNone(self.mapper.match("exposure", "asthma"))

    def test_call_returns_identifier_for_match_and_source_for_miss(self):
        self.assertTrue(self.mapper("exposure", "Drought").startswith("HEWM:"))
        self.assertEqual(
            "wholly novel survey term",
            self.mapper("health_impact", "wholly novel survey term"),
        )

    def test_annotation_metadata_lists_vocabulary_and_mappings(self):
        metadata = self.mapper.annotation_metadata("health_impact", "asthma")
        self.assertIn("source_vocabularies", metadata)
        self.assertEqual(
            "https://w3id.org/hew/measures/schema",
            metadata["source_vocabularies"][0],
        )

    def test_annotation_metadata_empty_for_miss(self):
        self.assertEqual({}, self.mapper.annotation_metadata("exposure", "nonexistent"))


if __name__ == "__main__":
    unittest.main()
