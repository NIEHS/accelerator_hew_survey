import json
import unittest
from pathlib import Path

from accelerator_core.utils.xcom_utils import DirectXcomPropsResolver
from accelerator_core.workflow.accel_data_models import IngestSourceDescriptor

from accelerator_hew_survey.survey_accel_source import SurveyAccelSource


class TestSurveyAccelSourceIntegration(unittest.TestCase):
    TEST_RESOURCES_DIR = Path(__file__).parent / "test_resources"
    OUTPUT_DIR = TEST_RESOURCES_DIR / "temp_dirs"

    def _input_path(self) -> Path:
        candidates = sorted(self.TEST_RESOURCES_DIR.glob("V_DR2_SEARCH_*.xlsx"))
        if not candidates:
            return self.TEST_RESOURCES_DIR / "V_DR2_SEARCH.xlsx"
        return candidates[-1]

    def test_ingest_writes_one_json_file_per_survey(self):
        input_path = self._input_path()
        if not input_path.exists():
            self.skipTest(
                "DR2 workbook is not present in integration_tests/test_resources"
            )

        self.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        for leftover in self.OUTPUT_DIR.glob("*.json"):
            leftover.unlink()

        descriptor = IngestSourceDescriptor()
        descriptor.ingest_identifier = "dr2-survey-integration-test"
        descriptor.ingest_item_id = "dr2_survey"
        descriptor.use_tempfiles = True

        source = SurveyAccelSource(
            descriptor,
            DirectXcomPropsResolver(
                temp_files_supported=True,
                temp_files_location=str(self.OUTPUT_DIR),
            ),
        )

        payload = source.ingest_single(str(input_path), {})

        self.assertTrue(payload.ingest_successful)
        self.assertFalse(payload.payload_inline)
        self.assertGreater(len(payload.payload_path), 0)

        output_paths = [Path(path) for path in payload.payload_path]
        self.assertTrue(all(path.parent == self.OUTPUT_DIR for path in output_paths))

        with output_paths[0].open(encoding="utf-8") as output_file:
            first_record = json.load(output_file)

        self.assertIn("source_resource_id", first_record["data"])
        self.assertEqual(
            "hew_survey_spreadsheet",
            first_record["technical_metadata"]["original_source_type"],
        )
        self.assertIn("core", first_record["data"])
        self.assertIn("administration", first_record["data"])


if __name__ == "__main__":
    unittest.main()
