"""Accelerator source component for HEW survey (webform) exports."""

from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from openpyxl import load_workbook

from accelerator_core.schema.models.base_model import create_timestamped_log
from accelerator_core.schema.templates.template_processor import AccelTemplateProcessor
from accelerator_core.utils.xcom_utils import XcomPropsResolver
from accelerator_core.workflow.accel_source_ingest import (
    AccelIngestComponent,
    IngestPayload,
    IngestSourceDescriptor,
)


REFERENCE_COLUMN = "resource_id"

CORE_COLUMNS = (
    "title",
    "subtitle",
    "description",
    "url",
    "phenx_url",
    "content_adapted_from",
    "date_resource_published",
    "date_resource_updated",
    "is_active",
)

SOURCE_ORG_COLUMNS: dict[str, str] = {"name": "source", "url": "source_url"}
CONTACT_COLUMNS: dict[str, str] = {
    "name": "contact_name",
    "email": "contact_email",
    "url": "contact_url",
}

ADMIN_COLUMNS: dict[str, str] = {
    "administered_by": "ADM",
    "administration_mode": "MOD",
    "administration_time": "LEN",
    "access_rights": "AV",
    "cde_integration": "CDE",
    "ease_of_use": "USE",
    "electronic_data_capture": "EDC",
    "readability_level": "FK",
    "language": "LAN",
    "question_count": "NUM",
    "resource_type": "RT",
}

FUNDING_CATEGORIES: dict[str, tuple[str, str]] = {
    "academic": ("FS_ACA_SOURCE_NAME", "FS_ACA_GRANT_NUM"),
    "international": ("FS_INT_SOURCE_NAME", "FS_INT_GRANT_NUM"),
    "nih": ("FS_NIH_SOURCE_NAME", "FS_NIH_GRANT_NUM"),
    "other_federal_agency": ("FS_OFA_SOURCE_NAME", "FS_OFA_GRANT_NUM"),
    "other": ("FS_OTH_SOURCE_NAME", "FS_OTH_GRANT_NUM"),
}

# Population top-level column — used to derive general_or_targeted boolean.
# Values are comma-separated DR2 codes (e.g. "POP_GEN" or "POP_AG,POP_SX").
POPULATION_COLUMN = "POP"
POPULATION_WRITEIN_COLUMN = "POP_WI"

# Taxonomy: slot → (value columns, write-in columns)
# Each cell may contain a single DR2 code or a comma-separated list of codes.
# Write-in columns contain free-text values entered by the submitter.
TAXONOMY_COLUMNS: dict[str, tuple[list[str], list[str]]] = {
    # Population targeting — split into 4 targeted slots in the crosswalk.
    # Age sub-columns (POP_AG_AT and POP_AG_CH carry child-level codes).
    "targeted_age": (
        ["POP_AG", "POP_AG_AT", "POP_AG_CH"],
        [],
    ),
    # Sex/gender sub-columns.
    "targeted_sex_or_gender": (
        ["POP_SX_W"],
        ["POP_SX_WI"],
    ),
    # Special population sub-columns.
    "targeted_special_population": (
        ["POP_SP", "POP_SP_ER"],
        ["POP_SP_WI"],
    ),
    # Occupation sub-columns.
    "targeted_occupation": (
        ["POP_WK"],
        ["POP_WK_WI"],
    ),
    # Event types — EV holds top-level codes; EV_EXW and EV_GEO hold sub-codes.
    "event_types": (
        ["EV", "EV_EXW", "EV_GEO"],
        ["EV_WI", "EV_EXW_WI", "EV_GEO_WI"],
    ),
    # Exposure agents — multi-level columns each hold comma-separated sub-codes.
    "exposure_agents": (
        ["EXP", "EXP_BIO", "EXP_BIO_VI", "EXP_BIO_VI_COV", "EXP_CH", "EXP_CH_AP", "EXP_PH"],
        ["EXP_PH_WI"],
    ),
    # Health impacts.
    "health_impacts": (
        ["HI", "HI_DV"],
        ["HI_WI"],
    ),
    # Special topics — ST_RR holds the vaccine sub-code.
    "special_topics": (
        ["ST", "ST_RR"],
        [],
    ),
    # Research program.
    "research_program": (
        ["RP"],
        ["RP_WI"],
    ),
}


def _clean(value: Any) -> Any:
    """Trim spreadsheet text while retaining non-text scalar values."""
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


def _unique(values: Iterable[Any]) -> list[Any]:
    """Return non-empty values once, preserving source order."""
    result = []
    for value in values:
        value = _clean(value)
        if value is not None and value not in result:
            result.append(value)
    return result


def _column_values(row: Mapping[str, Any], *headers: str) -> list[Any]:
    """Return all DR2 codes from one or more spreadsheet columns.

    Each cell may hold a single code (e.g. ``"EV_CON"``) or a
    comma-separated list (e.g. ``"EXP_CH_AP,EXP_CH_AS,EXP_CH_CD"``).
    All individual codes are collected, deduplicated, and returned in
    source order.
    """
    values: list[Any] = []
    for header in headers:
        value = row.get(header)
        cleaned = _clean(value)
        if cleaned is None:
            continue
        # Split on comma to handle multi-value cells from the DR2 export.
        for part in str(cleaned).split(","):
            part = part.strip()
            if part:
                values.append(part)
    return _unique(values)


def _get(row: Mapping[str, Any], header: str) -> Any:
    return _clean(row.get(header))


def _core(row: Mapping[str, Any]) -> dict[str, Any]:
    core: dict[str, Any] = {}
    for column in CORE_COLUMNS:
        value = _get(row, column)
        if isinstance(value, datetime):
            core[column] = value.isoformat()
        elif value is not None:
            core[column] = value
    return core


def _agent_block(row: Mapping[str, Any], columns: Mapping[str, str]) -> dict[str, Any]:
    block = {slot: _get(row, column) for slot, column in columns.items()}
    return {slot: value for slot, value in block.items() if value is not None}


def _admin(row: Mapping[str, Any]) -> dict[str, Any]:
    admin: dict[str, Any] = {}
    for slot, column in ADMIN_COLUMNS.items():
        value = _get(row, column)
        if value is not None:
            admin[slot] = value
    cde_yes = _get(row, "CDE_YES")
    if cde_yes is not None:
        admin["cde_yes_names"] = cde_yes
    # RT_WI holds a free-text resource type when RT = RT_WI (write-in).
    # Captured separately so the crosswalk can store it in additional_data.
    rt_wi = _get(row, "RT_WI")
    if rt_wi is not None:
        admin["resource_type_write_in"] = rt_wi
    return admin


def _funding(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    awards = []
    for category, (name_col, grant_col) in FUNDING_CATEGORIES.items():
        source_name = _get(row, name_col)
        grant_num = _get(row, grant_col)
        # Skip entirely if neither field has a value.
        if source_name is None and grant_num is None:
            continue
        # Emit if at least source_name is present, even without a grant number.
        # Normalise placeholder "N/A" strings to None so the crosswalk receives
        # a clean None rather than a literal string.
        if grant_num in ("N/A", "n/a"):
            grant_num = None
        awards.append(
            {
                "category": category,
                "source_name": source_name,
                "grant_num": grant_num,
            }
        )
    return awards


def _raw_values(row: Mapping[str, Any]) -> dict[str, Any]:
    result: OrderedDict[str, Any] = OrderedDict()
    for header, value in row.items():
        cleaned = _clean(value)
        if cleaned is None:
            continue
        if isinstance(cleaned, datetime):
            cleaned = cleaned.isoformat()
        result[header] = cleaned
    return dict(result)


def _record(resource_id: str, row: Mapping[str, Any]) -> dict[str, Any]:
    """Build the source-neutral record consumed by the HEW crosswalk."""
    record: dict[str, Any] = {
        "source": "hew_survey",
        "source_resource_id": resource_id,
        "core": _core(row),
        "source_organization": _agent_block(row, SOURCE_ORG_COLUMNS),
        "contact": _agent_block(row, CONTACT_COLUMNS),
        "administration": _admin(row),
        "funding_sources": _funding(row),
        "raw_values": _raw_values(row),
    }

    # Emit the top-level POP column as a separate block so the crosswalk can
    # derive general_or_targeted (POP_GEN → True) and skip targeted slots.
    pop_values = _column_values(row, POPULATION_COLUMN)
    pop_write_in = _column_values(row, POPULATION_WRITEIN_COLUMN)
    if pop_values or pop_write_in:
        record["population"] = {"values": pop_values, "write_in": pop_write_in}

    # Emit each taxonomy slot using the new (value_cols, write_in_cols) signature.
    for slot, (value_cols, write_in_cols) in TAXONOMY_COLUMNS.items():
        values = _column_values(row, *value_cols)
        write_in = _column_values(row, *write_in_cols)
        if values or write_in:
            record[slot] = {"values": values, "write_in": write_in}
    return record


class SurveyAccelSource(AccelIngestComponent):
    """Read a HEW survey webform export and emit one intermediate record per row."""

    def __init__(
        self,
        ingest_source_descriptor: IngestSourceDescriptor,
        xcom_props_resolver: XcomPropsResolver,
    ):
        super().__init__(ingest_source_descriptor, xcom_props_resolver)
        self.template_processor = AccelTemplateProcessor()

    def _wrap_record(
        self,
        record: dict[str, Any],
        ingest_file_name: str,
        extract_date: str,
    ) -> dict[str, Any]:
        """Wrap a survey intermediate record in the Accelerator envelope."""
        descriptor = self.ingest_source_descriptor
        source_identifier = record.get("source_resource_id")
        return self.template_processor.render_generic(
            record,
            submission={
                "submitter_name": descriptor.submitter_name or "",
                "submitter_email": descriptor.submitter_email or "",
                "submitter_comment": "",
            },
            technical_metadata={
                "created": extract_date,
                "modified": extract_date,
                "verified": "",
                "data_checksum": "",
                "target_schema_type": descriptor.ingest_type or "",
                "target_schema_version": descriptor.schema_version or "",
                "original_source_type": "hew_survey_spreadsheet",
                "original_source_identifier": str(source_identifier)
                if source_identifier is not None
                else None,
                "original_source_link": ingest_file_name,
                "additional_data": [],
                "history": [
                    create_timestamped_log(
                        f"ingest from landing zone: {ingest_file_name}"
                    ).to_dict()
                ],
                "dissemination_endpoints": [],
            },
        )

    @staticmethod
    def parse_workbook(identifier: str | Path) -> list[dict[str, Any]]:
        """Parse a HEW survey workbook without building Accelerator payloads."""
        workbook_path = Path(identifier)
        if not workbook_path.is_file():
            raise FileNotFoundError(f"HEW survey workbook not found: {workbook_path}")

        workbook = load_workbook(workbook_path, read_only=True, data_only=True)
        try:
            worksheet = workbook.active
            rows_iter = worksheet.iter_rows(values_only=True)
            try:
                header_row = next(rows_iter)
            except StopIteration as exc:
                raise ValueError("HEW survey workbook is empty") from exc

            headers = [_clean(h) for h in header_row]
            if REFERENCE_COLUMN not in headers:
                raise ValueError(
                    f"HEW survey workbook must contain '{REFERENCE_COLUMN}'"
                )

            resource_index = headers.index(REFERENCE_COLUMN)
            records: list[dict[str, Any]] = []
            for row_number, values in enumerate(rows_iter, start=2):
                row = {
                    header: value
                    for header, value in zip(headers, values)
                    if header is not None
                }
                if not any(_clean(value) is not None for value in row.values()):
                    continue
                resource_id = _clean(values[resource_index])
                if resource_id is None:
                    raise ValueError(
                        f"HEW survey row {row_number} contains data but no {REFERENCE_COLUMN}"
                    )
                records.append(_record(str(resource_id), row))
            return records
        finally:
            workbook.close()

    def ingest_single(
        self, identifier: str, additional_parameters: dict
    ) -> IngestPayload:
        """Ingest a survey workbook supplied as the source identifier."""
        workbook_path = Path(identifier)
        records = self.parse_workbook(workbook_path)
        ingest_file_name = workbook_path.name
        extract_date = datetime.now(timezone.utc).isoformat()
        self.ingest_source_descriptor.ingest_item_id = ingest_file_name
        self.ingest_source_descriptor.ingest_link = ingest_file_name
        self.ingest_source_descriptor.submit_date = (
            self.ingest_source_descriptor.submit_date or extract_date
        )
        ingest_payload = IngestPayload(self.ingest_source_descriptor)
        for record in records:
            accelerator_record = self._wrap_record(
                record, ingest_file_name, extract_date
            )
            self.report_individual(
                ingest_payload,
                record["source_resource_id"],
                accelerator_record,
            )
        self.ingest_source_descriptor.ingest_item_id = ingest_file_name
        self.ingest_source_descriptor.ingest_link = ingest_file_name
        ingest_payload.ingest_successful = True
        return ingest_payload
