import unittest
from pathlib import Path
from tempfile import NamedTemporaryFile

from openpyxl import Workbook

from accelerator_core.utils.xcom_utils import DirectXcomPropsResolver
from accelerator_core.workflow.accel_data_models import IngestSourceDescriptor

from accelerator_hew_survey.survey_accel_source import SurveyAccelSource


HEADERS = [
    "resource_id",
    "title",
    "subtitle",
    "description",
    "source",
    "source_url",
    "url",
    "contact_name",
    "contact_email",
    "date_resource_published",
    "is_active",
    "ADM",
    "MOD",
    "LAN",
    "CDE",
    "CDE_YES",
    "POP_WK",
    "POP_WK_WI",
    "EXP_CH",
    "HI",
    "HI_WI",
    "FS_ACA_SOURCE_NAME",
    "FS_ACA_GRANT_NUM",
    "FS_NIH_SOURCE_NAME",
    "FS_NIH_GRANT_NUM",
]


def _append_row(ws, row_dict):
    ws.append([row_dict.get(h) for h in HEADERS])


class TestSurveyAccelSource(unittest.TestCase):
    def source(self):
        descriptor = IngestSourceDescriptor()
        descriptor.ingest_identifier = "hew-survey-test-run"
        descriptor.ingest_item_id = "hew_survey"
        descriptor.use_tempfiles = False
        return SurveyAccelSource(
            descriptor,
            DirectXcomPropsResolver(
                temp_files_supported=False, temp_files_location=None
            ),
        )

    def _write_workbook(self, rows):
        temporary = NamedTemporaryFile(suffix=".xlsx", delete=False)
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.append(HEADERS)
        for row in rows:
            _append_row(worksheet, row)
        workbook.save(temporary.name)
        workbook.close()
        return Path(temporary.name)

    def test_parse_workbook_builds_one_record_per_row(self):
        path = self._write_workbook(
            [
                {
                    "resource_id": 5300,
                    "title": "Example Survey",
                    "description": "Blurb",
                    "source": "NIH",
                    "POP_WK": "Cleanup or Remediation Worker",
                },
                {
                    "resource_id": 6000,
                    "title": "Another Survey",
                },
            ]
        )
        records = SurveyAccelSource.parse_workbook(path)
        self.assertEqual(2, len(records))
        self.assertEqual("5300", records[0]["source_resource_id"])
        self.assertEqual("Example Survey", records[0]["core"]["title"])
        self.assertEqual("NIH", records[0]["source_organization"]["name"])
        self.assertEqual(
            ["Cleanup or Remediation Worker"],
            records[0]["population_tags"]["values"],
        )
        self.assertEqual("6000", records[1]["source_resource_id"])

    def test_admin_fields_read_by_column_code(self):
        path = self._write_workbook(
            [
                {
                    "resource_id": 100,
                    "ADM": "Medical Professional",
                    "MOD": "In-Person Interview",
                    "LAN": "English",
                    "CDE": "Yes",
                    "CDE_YES": "PhenX cardiovascular panel",
                }
            ]
        )
        records = SurveyAccelSource.parse_workbook(path)
        admin = records[0]["administration"]
        self.assertEqual("Medical Professional", admin["administered_by"])
        self.assertEqual("In-Person Interview", admin["administration_mode"])
        self.assertEqual("English", admin["language"])
        self.assertEqual("Yes", admin["cde_integration"])
        self.assertEqual("PhenX cardiovascular panel", admin["cde_yes_names"])

    def test_taxonomy_write_in_captured(self):
        path = self._write_workbook(
            [
                {
                    "resource_id": 200,
                    "HI": "Respiratory Disease",
                    "HI_WI": "novel custom term",
                }
            ]
        )
        records = SurveyAccelSource.parse_workbook(path)
        hi = records[0]["health_impacts"]
        self.assertEqual(["Respiratory Disease"], hi["values"])
        self.assertEqual(["novel custom term"], hi["write_in"])

    def test_funding_awards_require_grant_number(self):
        path = self._write_workbook(
            [
                {
                    "resource_id": 300,
                    "FS_ACA_SOURCE_NAME": "University Hospital",
                    "FS_ACA_GRANT_NUM": None,
                    "FS_NIH_SOURCE_NAME": "NIEHS",
                    "FS_NIH_GRANT_NUM": "R01ES000000",
                }
            ]
        )
        records = SurveyAccelSource.parse_workbook(path)
        awards = records[0]["funding_sources"]
        self.assertEqual(1, len(awards))
        self.assertEqual("nih", awards[0]["category"])
        self.assertEqual("R01ES000000", awards[0]["grant_num"])

    def test_ingest_single_wraps_records_in_envelope(self):
        path = self._write_workbook(
            [
                {
                    "resource_id": 400,
                    "title": "Wrapped",
                }
            ]
        )
        source = self.source()
        payload = source.ingest_single(str(path), {})
        self.assertTrue(payload.ingest_successful)
        self.assertEqual(1, len(payload.payload))
        wrapped = payload.payload[0]
        self.assertEqual("400", wrapped["data"]["source_resource_id"])
        self.assertEqual(
            "hew_survey_spreadsheet",
            wrapped["technical_metadata"]["original_source_type"],
        )
        self.assertIn(
            "ingest from landing zone",
            wrapped["technical_metadata"]["history"][0]["msg"],
        )

    def test_missing_resource_id_column_raises(self):
        temporary = NamedTemporaryFile(suffix=".xlsx", delete=False)
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.append(["title", "description"])
        worksheet.append(["x", "y"])
        workbook.save(temporary.name)
        workbook.close()
        with self.assertRaisesRegex(ValueError, "resource_id"):
            SurveyAccelSource.parse_workbook(temporary.name)

    def test_empty_rows_are_skipped(self):
        path = self._write_workbook(
            [
                {"resource_id": 500, "title": "Real"},
                {},
            ]
        )
        records = SurveyAccelSource.parse_workbook(path)
        self.assertEqual(1, len(records))


if __name__ == "__main__":
    unittest.main()
