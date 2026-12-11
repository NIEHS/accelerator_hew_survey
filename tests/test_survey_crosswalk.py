import json
import unittest
from pathlib import Path
from unittest.mock import patch

from accelerator_core.utils.xcom_utils import DirectXcomPropsResolver

from accelerator_hew_survey import survey_crosswalk
from accelerator_hew_survey.survey_crosswalk import (
    SurveyToHEWCrosswalk,
    _parse_publication_date,
    _resource_id,
    _slug,
)


class _NoopValidator:
    def validate(self, instance):
        return


def _stub_validator():
    return _NoopValidator()


_STUB_ENUMS = {
    "AdministeredByEnum": frozenset([
        "medical_professional",
        "researcher_or_professional_interviewer",
        "research_team",
        "clinician",
        "community_health_worker",
        "self_administered",
        "trained_interviewer",
    ]),
    "AdministrationModeEnum": frozenset([
        "in_person_interview",
        "phone_interview",
        "online_web_based",
        "paper_based",
        "mixed_mode",
    ]),
    "EaseOfUseEnum": frozenset(["easy", "moderate", "difficult"]),
    "ElectronicDataCaptureEnum": frozenset(["redcap", "kobo_toolbox", "qualtrics", "other"]),
    "AccessRightsEnum": frozenset([
        "public",
        "registered_access",
        "controlled_access",
        "embargoed",
        "restricted",
        "unknown",
    ]),
}


def _stub_enum_values(name):
    return _STUB_ENUMS.get(name, frozenset())


class TestSurveyCrosswalkPure(unittest.TestCase):
    def test_parse_publication_date_accepts_year_only(self):
        self.assertEqual("2024", _parse_publication_date("2024"))

    def test_parse_publication_date_accepts_full_date(self):
        self.assertEqual("2024-03-15", _parse_publication_date("2024-03-15"))

    def test_parse_publication_date_handles_iso_timestamps(self):
        self.assertEqual("2024-03-15", _parse_publication_date("2024-03-15T14:30:00"))

    def test_parse_publication_date_accepts_year_month(self):
        self.assertEqual("2024-03", _parse_publication_date("2024-03"))

    def test_parse_publication_date_returns_none_for_junk(self):
        self.assertIsNone(_parse_publication_date("not a date"))
        self.assertIsNone(_parse_publication_date(None))

    def test_resource_id_minting(self):
        self.assertEqual("HEWRES:dr2-5300", _resource_id("5300"))

    def test_slug_normalizes_source_name(self):
        self.assertEqual(
            "national_institutes_of_health_nih",
            _slug("National Institutes of Health (NIH)"),
        )


class TestSurveyCrosswalkTranslate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._patch_validator = patch.object(
            survey_crosswalk, "_survey_validator", _stub_validator
        )
        cls._patch_enums = patch.object(
            survey_crosswalk, "_enum_values", _stub_enum_values
        )
        cls._patch_validator.start()
        cls._patch_enums.start()

    @classmethod
    def tearDownClass(cls):
        cls._patch_validator.stop()
        cls._patch_enums.stop()

    def _crosswalk(self):
        return SurveyToHEWCrosswalk(
            DirectXcomPropsResolver(False, None),
            jsonld_serializer=lambda instance, class_name: instance,
        )

    def _payload(self):
        with (
            Path(__file__).parent / "test_resources" / "survey_crosswalk.json"
        ).open(encoding="utf-8") as source:
            return json.load(source)

    def test_translate_minimal_record_sets_type_pin(self):
        crosswalk = self._crosswalk()
        technical: dict = {}
        resource = crosswalk.translate_to_linkml(
            {
                "source_resource_id": "100",
                "core": {"title": "Short", "description": "Body"},
            },
            technical,
        )
        self.assertEqual("HEWRES:dr2-100", resource["id"])
        self.assertEqual("survey_instrument", resource["resource_type"])
        self.assertEqual("Short", resource["title"])

    def test_translate_full_record_populates_survey_instrument(self):
        crosswalk = self._crosswalk()
        technical = {"history": [], "additional_data": []}
        resource = crosswalk.translate_to_linkml(self._payload(), technical)

        self.assertEqual("HEWRES:dr2-5300", resource["id"])
        self.assertEqual("GuLF STUDY", resource["title"])
        self.assertEqual("Gulf Long-Term Follow-Up Study", resource["subtitle"])
        self.assertEqual("2011-09-07", resource["publication_date"])
        self.assertEqual("active", resource["status"])
        self.assertEqual("https://gulfstudy.nih.gov/en/index.html", resource["url"])
        # source_organization is a CURIE reference; detail is in source_organization_details
        self.assertIsInstance(resource["source_organization"], str)
        self.assertIn("ORG:dr2-", resource["source_organization"])
        self.assertEqual(resource["source_organization"], resource["source_organization_details"]["reference_id"])
        self.assertEqual("National Institutes of Health (NIH)", resource["source_organization_details"]["name"])
        # contacts is a list of CURIE references; detail is in contacts_details
        self.assertEqual(1, len(resource["contacts"]))
        self.assertIsInstance(resource["contacts"][0], str)
        self.assertIn("PERSON:dr2-", resource["contacts"][0])
        self.assertEqual(1, len(resource["contacts_details"]))
        self.assertEqual(resource["contacts"][0], resource["contacts_details"][0]["reference_id"])
        self.assertEqual(["HEWFUND:dr2-5300-nih"], resource["funding_sources"])

    def test_admin_enum_fields_normalized_from_labels(self):
        crosswalk = self._crosswalk()
        technical: dict = {}
        resource = crosswalk.translate_to_linkml(self._payload(), technical)
        self.assertEqual(
            "researcher_or_professional_interviewer", resource["administered_by"]
        )
        self.assertEqual("in_person_interview", resource["administration_mode"])

    def test_language_mapped_to_bcp47(self):
        crosswalk = self._crosswalk()
        technical: dict = {}
        resource = crosswalk.translate_to_linkml(self._payload(), technical)
        self.assertEqual("en", resource["language"])

    def test_cde_integration_mapped_to_bool(self):
        crosswalk = self._crosswalk()
        technical: dict = {}
        resource = crosswalk.translate_to_linkml(self._payload(), technical)
        self.assertTrue(resource["cde_integration"])

    def test_cde_yes_names_preserved_in_additional_data(self):
        crosswalk = self._crosswalk()
        technical = {"history": [], "additional_data": []}
        crosswalk.translate_to_linkml(self._payload(), technical)
        stashed = [
            entry for entry in technical["additional_data"] if "cde_yes_names" in entry
        ]
        self.assertEqual(1, len(stashed))
        self.assertEqual(
            "PhenX disaster research toolkit", stashed[0]["cde_yes_names"]
        )

    def test_resource_updated_date_preserved_on_envelope(self):
        crosswalk = self._crosswalk()
        technical: dict = {}
        crosswalk.translate_to_linkml(self._payload(), technical)
        self.assertIn("modified", technical)

    def test_taxonomy_slots_contain_only_hewm_curies_or_go_to_additional_data(self):
        crosswalk = self._crosswalk()
        technical = {"history": [], "additional_data": []}
        resource = crosswalk.translate_to_linkml(self._payload(), technical)
        for slot in (
            "population_tags",
            "event_types",
            "exposure_agents",
            "health_impacts",
            "special_topics",
            "research_program",
        ):
            if slot in resource:
                for value in resource[slot]:
                    self.assertTrue(
                        value.startswith("HEWM:"),
                        msg=f"{slot} entry {value!r} should be a HEWM CURIE",
                    )

    def test_phenx_url_goes_to_related_resources(self):
        crosswalk = self._crosswalk()
        technical: dict = {}
        resource = crosswalk.translate_to_linkml(
            {
                "source_resource_id": "42",
                "core": {
                    "title": "x",
                    "phenx_url": "https://www.phenxtoolkit.org/protocols/view/180301",
                },
            },
            technical,
        )
        self.assertNotIn("same_as", resource)
        self.assertEqual(
            ["https://www.phenxtoolkit.org/protocols/view/180301"],
            resource["related_resources"],
        )


if __name__ == "__main__":
    unittest.main()
