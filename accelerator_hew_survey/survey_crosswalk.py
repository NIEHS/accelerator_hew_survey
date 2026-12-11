"""Crosswalk HEW survey intermediate records into the HEW LinkML SurveyInstrument shape."""

from __future__ import annotations

import json
import re
from datetime import datetime
from functools import lru_cache, partial
from pathlib import Path
from typing import Any, Callable

from accelerator_core.schema.templates.template_processor import AccelTemplateProcessor
from accelerator_core.utils.xcom_utils import XcomPropsResolver
from accelerator_core.workflow.accel_source_ingest import IngestPayload
from accelerator_core.workflow.crosswalk import Crosswalk

from accelerator_hew_survey.hew_measures_crosswalk import HEWMeasuresTermMapper


TermMapper = Callable[[str, str], str]
JsonLdSerializer = Callable[..., dict[str, Any]]

RESOURCE_PREFIX = "HEWRES:dr2-"
ORG_PREFIX = "ORG:dr2-"
PERSON_PREFIX = "PERSON:dr2-"
FUNDING_PREFIX = "HEWFUND:dr2-"

# Taxonomy: intermediate record slot → HEWMeasures category
TAXONOMY_SLOTS: dict[str, str] = {
    "population_tags": "population",
    "event_types": "event",
    "exposure_agents": "exposure",
    "health_impacts": "health_impact",
    "special_topics": "special_topic",
    "research_program": "research_program",
}

_LANGUAGE_BCP47: dict[str, str] = {
    "english": "en",
    "spanish": "es",
    "french": "fr",
    "german": "de",
    "portuguese": "pt",
    "chinese": "zh",
    "japanese": "ja",
    "arabic": "ar",
    "haitian_creole": "ht",
    "haitian": "ht",
    "creole": "ht",
    "vietnamese": "vi",
    "korean": "ko",
    "tagalog": "tl",
    "russian": "ru",
    "italian": "it",
    "polish": "pl",
}


def _slug(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value).lower()).strip("_")


def _unique_strings(values: list[Any]) -> list[str]:
    result: list[str] = []
    for value in values:
        if value is None:
            continue
        text = str(value)
        if text and text not in result:
            result.append(text)
    return result


def _parse_publication_date(raw: Any) -> str | None:
    """Return a HEW-compatible publication_date string (YYYY, YYYY-MM, YYYY-MM-DD)."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.date().isoformat()
    text = str(raw).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
        return parsed.date().isoformat()
    except ValueError:
        pass
    if re.fullmatch(r"\d{4}", text):
        return text
    if re.fullmatch(r"\d{4}-\d{2}", text):
        return text
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text
    try:
        parsed = datetime.strptime(text[:10], "%Y-%m-%d")
        return parsed.date().isoformat()
    except ValueError:
        return None


def _enum_value(
    value: Any,
    allowed: frozenset[str],
    aliases: dict[str, str] | None = None,
) -> str | None:
    """Normalize a display label to an enum member without inventing new values."""
    if not value:
        return None
    normalized = re.sub(r"[^a-z0-9]+", "_", str(value).lower()).strip("_")
    aliases = aliases or {}
    candidate = aliases.get(normalized, normalized)
    return candidate if candidate in allowed else None


def _language_bcp47(value: Any) -> str | None:
    if not value:
        return None
    normalized = re.sub(r"[^a-z0-9]+", "_", str(value).lower()).strip("_")
    return _LANGUAGE_BCP47.get(normalized)


def _hew_schema_path() -> Path:
    """Locate the installed model's canonical modular HEW schema."""
    try:
        from hew_model.jsonld import SCHEMA_PATH
    except ImportError as exc:
        raise ImportError(
            "The HEW model package is required for survey JSON-LD output; "
            "install the accelerator_hew_survey requirements"
        ) from exc
    return SCHEMA_PATH


@lru_cache(maxsize=None)
def _enum_values(enum_name: str) -> frozenset[str]:
    """Read closed vocabularies from the installed HEW model."""
    from linkml_runtime.utils.schemaview import SchemaView

    definition = SchemaView(str(_hew_schema_path())).get_enum(enum_name, strict=True)
    return frozenset(definition.permissible_values)


@lru_cache(maxsize=1)
def _survey_validator():
    """Compile the canonical SurveyInstrument contract once per process."""
    from jsonschema import Draft7Validator, FormatChecker
    from linkml.generators.jsonschemagen import JsonSchemaGenerator

    schema = json.loads(
        JsonSchemaGenerator(
            str(_hew_schema_path()), top_class="SurveyInstrument", not_closed=False
        ).serialize()
    )
    return Draft7Validator(schema, format_checker=FormatChecker())


def _resource_id(resource_id: str) -> str:
    return f"{RESOURCE_PREFIX}{resource_id}"


def _organization_id(source_name: str, resource_id: str) -> str:
    slug = _slug(source_name)
    return f"{ORG_PREFIX}{slug}" if slug else f"{ORG_PREFIX}res_{resource_id}"


def _person_id(contact_name: str, resource_id: str) -> str:
    slug = _slug(contact_name)
    return f"{PERSON_PREFIX}{slug}" if slug else f"{PERSON_PREFIX}res_{resource_id}"


def _funding_id(resource_id: str, category: str) -> str:
    return f"{FUNDING_PREFIX}{resource_id}-{_slug(category)}"


class SurveyToHEWCrosswalk(Crosswalk):
    """Convert HEW survey intermediate records to HEW SurveyInstrument JSON-LD."""

    def __init__(
        self,
        xcom_props_resolver: XcomPropsResolver,
        term_mapper: TermMapper | None = None,
        jsonld_serializer: JsonLdSerializer | None = None,
    ):
        super().__init__(xcom_props_resolver)
        self.term_mapper = term_mapper or HEWMeasuresTermMapper()
        self.jsonld_serializer = jsonld_serializer or self._load_jsonld_serializer()
        self.template_processor = AccelTemplateProcessor()

    @staticmethod
    def _load_jsonld_serializer() -> JsonLdSerializer:
        """Load the serializer from the reusable HEW model package."""
        schema_path = _hew_schema_path()
        from hew_model.jsonld import to_jsonld

        return partial(to_jsonld, schema_path=schema_path)

    @staticmethod
    def _canonical_context() -> dict[str, Any]:
        """Load the JSON-LD context generated for the installed HEW schema."""
        schema_path = _hew_schema_path()
        from hew_model.jsonld import generate_context

        context_document = generate_context(schema_path)
        context = context_document.get("@context")
        if not isinstance(context, dict):
            raise RuntimeError("The HEW model generated an invalid JSON-LD context")
        return context

    def transform(self, ingest_result: IngestPayload) -> IngestPayload:
        """Resolve and crosswalk every survey intermediate record."""
        output_payload = IngestPayload(ingest_result.ingest_source_descriptor)
        payload_length = self.get_payload_length(ingest_result)

        for index in range(payload_length):
            input_record = self.payload_resolve(ingest_result, index)
            payload = input_record["data"]
            source_metadata = input_record["technical_metadata"]

            linkml_record = self.translate_to_linkml(payload, source_metadata)
            jsonld_record = self.jsonld_serializer(
                linkml_record,
                class_name="SurveyInstrument",
            )
            if not jsonld_record.get("@context"):
                jsonld_record["@context"] = self._canonical_context()

            descriptor = ingest_result.ingest_source_descriptor
            source_submission = input_record.get("submission") or {}
            accelerator_record = self.template_processor.render_generic(
                jsonld_record,
                submission=source_submission,
                technical_metadata=source_metadata,
            )
            self.report_individual(
                output_payload, linkml_record["id"], accelerator_record
            )
            descriptor.ingest_item_id = source_metadata.get(
                "original_source_identifier"
            )
            descriptor.ingest_link = source_metadata.get("original_source_link")

        output_payload.ingest_successful = True
        return output_payload

    def translate_to_linkml(
        self,
        payload: dict[str, Any],
        technical_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build a HEW SurveyInstrument from a survey source record or ingest envelope."""
        source_record = payload.get("data", payload)
        if not isinstance(source_record, dict):
            raise ValueError("Survey ingest record data must be an object")

        resource_key = str(source_record["source_resource_id"])
        resource_id = _resource_id(resource_key)
        core = source_record.get("core", {})

        resource: dict[str, Any] = {
            "id": resource_id,
            "resource_type": "survey_instrument",
            "title": core.get("title"),
        }

        for field in ("subtitle", "description"):
            value = core.get(field)
            if value is not None:
                resource[field] = value

        url = core.get("url")
        if url is not None:
            resource["url"] = url

        publication_date = _parse_publication_date(core.get("date_resource_published"))
        if publication_date:
            resource["publication_date"] = publication_date

        if core.get("is_active") in (1, True, "1", "true", "True"):
            resource["status"] = "active"

        if technical_metadata is not None and core.get("date_resource_updated"):
            technical_metadata["modified"] = str(core["date_resource_updated"])

        phenx_url = core.get("phenx_url")
        if phenx_url:
            resource["related_resources"] = [str(phenx_url)]

        adapted_from = core.get("content_adapted_from")
        if adapted_from is not None:
            resource["adapted_from"] = [str(adapted_from)]

        source_org_curie, source_org_detail = self._source_organization(
            source_record.get("source_organization", {}), resource_key
        )
        if source_org_curie:
            resource["source_organization"] = source_org_curie
        if source_org_detail:
            resource["source_organization_details"] = source_org_detail

        contact_curies, contact_details = self._contacts(
            source_record.get("contact", {}), resource_key
        )
        if contact_curies:
            resource["contacts"] = contact_curies
        if contact_details:
            resource["contacts_details"] = contact_details

        funding_sources = self._funding_sources(
            source_record.get("funding_sources", []), resource_key
        )
        if funding_sources:
            resource["funding_sources"] = funding_sources

        self._apply_admin(source_record, resource, technical_metadata)
        self._apply_taxonomy(source_record, resource, technical_metadata)

        cde_yes = source_record.get("administration", {}).get("cde_yes_names")
        if cde_yes and technical_metadata is not None:
            additional = technical_metadata.setdefault("additional_data", [])
            additional.append({"cde_yes_names": cde_yes})

        resource = {key: value for key, value in resource.items() if value not in (None, [], {})}
        _survey_validator().validate(resource)
        return resource

    def _source_organization(
        self, block: dict[str, Any], resource_key: str
    ) -> tuple[str | None, dict[str, Any] | None]:
        """Return (curie, EntityReference detail) for the source organization.

        The curie goes into source_organization (reference slot).
        The EntityReference dict goes into source_organization_details (inlined detail slot).
        """
        name = block.get("name")
        if not name:
            return None, None
        org_id = _organization_id(name, resource_key)
        detail: dict[str, Any] = {"reference_id": org_id, "name": name}
        if block.get("url"):
            detail["description"] = block["url"]
        return org_id, detail

    def _contacts(
        self, block: dict[str, Any], resource_key: str
    ) -> tuple[list[str], list[dict[str, Any]]]:
        """Return (curie list, EntityReference detail list) for the contact.

        The curie list goes into contacts (reference slot).
        The EntityReference list goes into contacts_details (inlined detail slot).
        """
        name = block.get("name")
        email = block.get("email")
        url = block.get("url")
        if not any((name, email, url)):
            return [], []
        contact_id = _person_id(name or resource_key, resource_key)
        detail: dict[str, Any] = {"reference_id": contact_id}
        if name:
            detail["name"] = name
        if email:
            detail["email"] = email
        if url:
            detail["description"] = url
        return [contact_id], [detail]

    def _funding_sources(
        self, awards: list[dict[str, Any]], resource_key: str
    ) -> list[str]:
        """Emit funding_sources[] as CURIE references."""
        return [_funding_id(resource_key, award["category"]) for award in awards]

    def _apply_admin(
        self,
        source_record: dict[str, Any],
        resource: dict[str, Any],
        technical_metadata: dict[str, Any] | None,
    ) -> None:
        admin = source_record.get("administration", {}) or {}

        for slot, enum_name in [
            ("administered_by", "AdministeredByEnum"),
            ("administration_mode", "AdministrationModeEnum"),
            ("ease_of_use", "EaseOfUseEnum"),
            ("electronic_data_capture", "ElectronicDataCaptureEnum"),
        ]:
            value = admin.get(slot)
            if value:
                mapped = _enum_value(value, _enum_values(enum_name))
                if mapped:
                    resource[slot] = mapped

        av_value = admin.get("access_rights")
        if av_value:
            mapped = _enum_value(av_value, _enum_values("AccessRightsEnum"))
            if mapped:
                resource["access_rights"] = mapped

        lang_value = admin.get("language")
        if lang_value:
            bcp47 = _language_bcp47(lang_value)
            if bcp47:
                resource["language"] = bcp47

        cde_value = admin.get("cde_integration")
        if cde_value is not None:
            normalized = re.sub(r"[^a-z0-9]+", "_", str(cde_value).lower()).strip("_")
            if normalized in ("yes", "true", "1"):
                resource["cde_integration"] = True
            elif normalized in ("no", "false", "0"):
                resource["cde_integration"] = False

        time_val = admin.get("administration_time")
        if time_val:
            resource["administration_time"] = str(time_val)

        num_val = admin.get("question_count")
        if num_val:
            resource["question_count"] = str(num_val)

        fk_val = admin.get("readability_level")
        if fk_val is not None:
            try:
                resource["readability_level"] = float(fk_val)
            except (TypeError, ValueError):
                pass

    def _apply_taxonomy(
        self,
        source_record: dict[str, Any],
        resource: dict[str, Any],
        technical_metadata: dict[str, Any] | None,
    ) -> None:
        for slot, mapper_category in TAXONOMY_SLOTS.items():
            taxonomy_data = source_record.get(slot)
            if not taxonomy_data:
                continue
            matched: list[str] = []
            unmatched: list[str] = []
            seen: set[str] = set()
            for label in taxonomy_data.get("values", []):
                term = self.term_mapper.match(mapper_category, str(label))
                if term is None:
                    unmatched.append(str(label))
                elif term.identifier not in seen:
                    matched.append(term.identifier)
                    seen.add(term.identifier)
            for label in taxonomy_data.get("write_in", []):
                term = self.term_mapper.match(mapper_category, str(label))
                if term is None:
                    unmatched.append(str(label))
                elif term.identifier not in seen:
                    matched.append(term.identifier)
                    seen.add(term.identifier)
            if matched:
                resource[slot] = matched
            if unmatched and technical_metadata is not None:
                additional = technical_metadata.setdefault("additional_data", [])
                additional.append({f"unmapped_{slot}_labels": _unique_strings(unmatched)})
