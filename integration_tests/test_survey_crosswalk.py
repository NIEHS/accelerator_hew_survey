import unittest
from pathlib import Path

from accelerator_core.utils.xcom_utils import DirectXcomPropsResolver
from accelerator_core.workflow.accel_data_models import IngestSourceDescriptor

from accelerator_hew_survey.survey_accel_source import SurveyAccelSource
from accelerator_hew_survey.survey_crosswalk import SurveyToHEWCrosswalk


class TestSurveyCrosswalkIntegration(unittest.TestCase):
    """End-to-end test: parse survey workbook → wrap → crosswalk → validate.

    Runs only when the real DR2 workbook is present AND the HEW model is
    installed. Both conditions are required because the crosswalk validates
    against the LinkML-generated JSON Schema for ``SurveyInstrument``.
    """

    TEST_RESOURCES_DIR = Path(__file__).parent / "test_resources"

    def _input_path(self) -> Path:
        candidates = sorted(self.TEST_RESOURCES_DIR.glob("V_DR2_SEARCH_*.xlsx"))
        if not candidates:
            return self.TEST_RESOURCES_DIR / "V_DR2_SEARCH.xlsx"
        return candidates[-1]

    def test_end_to_end_ingest_and_crosswalk(self):
        input_path = self._input_path()
        if not input_path.exists():
            self.skipTest("DR2 workbook not present in integration_tests/test_resources")
        try:
            import hew_model.jsonld  # noqa: F401
        except ImportError:
            self.skipTest("hew-data-commons-model is not installed")

        descriptor = IngestSourceDescriptor()
        descriptor.ingest_identifier = "dr2-crosswalk-integration-test"
        descriptor.ingest_item_id = "dr2_survey"
        descriptor.use_tempfiles = False

        resolver = DirectXcomPropsResolver(
            temp_files_supported=False, temp_files_location=None
        )
        source = SurveyAccelSource(descriptor, resolver)
        ingest_payload = source.ingest_single(str(input_path), {})
        self.assertTrue(ingest_payload.ingest_successful)
        self.assertGreater(len(ingest_payload.payload), 0)

        crosswalk = SurveyToHEWCrosswalk(resolver)
        output = crosswalk.transform(ingest_payload)
        self.assertTrue(output.ingest_successful)
        self.assertEqual(len(ingest_payload.payload), len(output.payload))

        first = output.payload[0]
        self.assertTrue(first["data"]["id"].startswith("HEWRES:dr2-"))
        self.assertEqual("survey_instrument", first["data"]["resource_type"])


if __name__ == "__main__":
    unittest.main()
