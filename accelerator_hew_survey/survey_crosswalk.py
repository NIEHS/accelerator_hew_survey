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

JsonLdSerializer = Callable[..., dict[str, Any]]

RESOURCE_PREFIX = "HEWRES:dr2-"
ORG_PREFIX = "ORG:dr2-"
PERSON_PREFIX = "PERSON:dr2-"
FUNDING_PREFIX = "HEWFUND:dr2-"

# Taxonomy slots that map directly from DR2 code columns to a single enum.
# Each entry: slot name → enum name in hew_survey.yaml.
# The crosswalk resolves DR2 codes → enum keys via _meaning_to_enum_key().
TAXONOMY_ENUM_SLOTS: dict[str, str] = {
    "event_types": "EventTypeEnum",
    "exposure_agents": "ExposureAgentEnum",
    "health_impacts": "HealthImpactEnum",
    "special_topics": "SpecialTopicEnum",
    "research_program": "ResearchProgramEnum",
}

# Population targeting slots — each maps DR2 POP_* sub-codes to a typed enum.
TARGETED_POP_SLOTS: dict[str, str] = {
    "targeted_age": "TargetedAgeEnum",
    "targeted_sex_or_gender": "TargetedSexOrGenderEnum",
    "targeted_special_population": "TargetedSpecialPopulationEnum",
    "targeted_occupation": "TargetedOccupationEnum",
}

# DR2 code that signals a general (non-targeted) population.
POP_GENERAL_CODE = "POP_GEN"

# LAN DR2 code → BCP 47 tag for the language slot (still range: string in schema).
_LAN_TO_BCP47: dict[str, str] = {
    "LAN_AR": "ar",
    "LAN_CH": "zh",
    "LAN_EN": "en",
    "LAN_FR": "fr",
    "LAN_RU": "ru",
    "LAN_SP": "es",
}

# DR2 AV_* code → HEW AccessRightsEnum key.
# AccessRightsEnum in hew_core.yaml has no meaning: fields so a static
# map is used instead of _meaning_to_enum_key().
_AV_TO_ACCESS_RIGHTS: dict[str, str] = {
    "AV_PUB": "public",             # Publicly Available, No Cost
    "AV_UP":  "registered_access",  # Use with Permission, No Cost but Request Required
    "AV_FEE": "restricted",         # Proprietary, Fee or Purchase Required
    "AV_PNC": "registered_access",  # Proprietary, No Cost but Training Required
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


def _dr2_code_to_enum_key(code: str, meaning_map: dict[str, str]) -> str | None:
    """Resolve a raw DR2 code string to its enum permissible-value key.

    ``meaning_map`` is a ``{dr2_code: enum_key}`` dict built by
    :func:`_meaning_to_enum_key`.  Returns ``None`` when the code is not
    present in the enum (e.g. write-in sentinel codes like ``POP_WI``).
    """
    return meaning_map.get(code.strip()) if code else None


def _language_bcp47(value: Any) -> str | None:
    """Map a DR2 LAN_* code (or comma-separated list) to a BCP 47 tag.

    Returns the BCP 47 tag for the first recognised language code found.
    Multi-language resources store comma-separated codes (e.g. ``"LAN_EN,LAN_FR"``);
    we return only the first match since the schema slot is single-valued.
    """
    if not value:
        return None
    for part in str(value).split(","):
        tag = _LAN_TO_BCP47.get(part.strip())
        if tag:
            return tag
    return None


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


@lru_cache(maxsize=None)
def _meaning_to_enum_key(enum_name: str) -> dict[str, str]:
    """Build a ``{dr2_code: enum_key}`` reverse-lookup from an enum's ``meaning`` fields.

    Every permissible value in the HEW survey enums carries a ``meaning``
    of the form ``DR2:<CODE>`` (e.g. ``DR2:EXP_BIO``).  This function strips
    the ``DR2:`` prefix and returns the mapping so the crosswalk can resolve
    raw spreadsheet codes (``"EXP_BIO"``) to their human-readable enum keys
    (``"biological_or_infectious_agent"``) without hard-coding any translation
    table.

    For ``EventTypeEnum`` the enum key *is* the DR2 code, so the dict maps
    e.g. ``"EV_CON"`` → ``"EV_CON"``.

    Returns an empty dict when the enum is not present in the installed schema
    (e.g. a new enum added to the local schema that has not yet been packaged),
    so callers degrade gracefully rather than crashing.
    """
    from linkml_runtime.utils.schemaview import SchemaView

    view = SchemaView(str(_hew_schema_path()))
    enum_def = view.get_enum(enum_name, strict=False)
    if enum_def is None:
        import logging
        logging.getLogger(__name__).warning(
            "Enum %r not found in installed HEW schema — skipping mapping. "
            "Re-install the hew-model package to pick up new enums.",
            enum_name,
        )
        return {}
    result: dict[str, str] = {}
    for key, pv in enum_def.permissible_values.items():
        if pv.meaning:
            # meaning stored as "DR2:POP_AG_ANY" — extract the code after ":"
            dr2_code = str(pv.meaning).split(":")[-1]
            result[dr2_code] = key
    return result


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
        jsonld_serializer: JsonLdSerializer | None = None,
    ):
        super().__init__(xcom_props_resolver)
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

        # --- administered_by: multivalued — collect ALL valid ADM_* codes. ---
        # The spreadsheet stores comma-separated codes e.g. "ADM_MED,ADM_RP,ADM_SL".
        # The slot is now multivalued so all valid matches are stored as a list.
        raw_adm = admin.get("administered_by")
        if raw_adm:
            mm_adm = _meaning_to_enum_key("AdministeredByEnum")
            adm_matched: list[str] = []
            for code in str(raw_adm).split(","):
                key = _dr2_code_to_enum_key(code.strip(), mm_adm)
                if key and key not in adm_matched:
                    adm_matched.append(key)
            if adm_matched:
                resource["administered_by"] = adm_matched

        # --- Single-valued admin enum slots. ---
        for slot, enum_name in [
            ("administration_mode", "AdministrationModeEnum"),
            ("ease_of_use", "EaseOfUseEnum"),
            ("electronic_data_capture", "ElectronicDataCaptureEnum"),
        ]:
            raw = admin.get(slot)
            if not raw:
                continue
            meaning_map = _meaning_to_enum_key(enum_name)
            if meaning_map:
                for code in str(raw).split(","):
                    key = _dr2_code_to_enum_key(code.strip(), meaning_map)
                    if key:
                        resource[slot] = key
                        break
            else:
                normalized = re.sub(r"[^a-z0-9]+", "_", str(raw).lower()).strip("_")
                if normalized in _enum_values(enum_name):
                    resource[slot] = normalized

        # --- Access rights: static AV_* → AccessRightsEnum map. ---
        # hew_core.yaml AccessRightsEnum has no meaning: fields so _meaning_to_enum_key
        # returns nothing. Use the hardcoded _AV_TO_ACCESS_RIGHTS map instead.
        av_raw = admin.get("access_rights")
        if av_raw:
            for code in str(av_raw).split(","):
                key = _AV_TO_ACCESS_RIGHTS.get(code.strip().upper())
                if key:
                    resource["access_rights"] = key
                    break

        # --- Language (LAN_* codes → BCP 47 strings). ---
        # The schema language slot is single-valued so only the first recognised
        # code is stored there.  Any additional languages are saved as human-readable
        # BCP 47 tags in additional_data so no data is silently dropped.
        lang_raw = admin.get("language")
        if lang_raw:
            all_tags: list[str] = []
            for part in str(lang_raw).split(","):
                tag = _LAN_TO_BCP47.get(part.strip())
                if tag and tag not in all_tags:
                    all_tags.append(tag)
            if all_tags:
                resource["language"] = all_tags[0]          # first → slot
                if len(all_tags) > 1 and technical_metadata is not None:
                    additional = technical_metadata.setdefault("additional_data", [])
                    additional.append({"additional_languages": all_tags[1:]})

        # --- CDE integration (Yes / No radio → boolean). ---
        cde_value = admin.get("cde_integration")
        if cde_value is not None:
            # Spreadsheet stores DR2 codes "CDE_YES" / "CDE_NO" as well as
            # plain boolean strings.  Normalise both forms.
            normalized = re.sub(r"[^a-z0-9]+", "_", str(cde_value).lower()).strip("_")
            if normalized in ("yes", "true", "1", "cde_yes"):
                resource["cde_integration"] = True
            elif normalized in ("no", "false", "0", "cde_no"):
                resource["cde_integration"] = False

        # --- Administration time (LEN_* code → AdministrationTimeEnum key). ---
        time_raw = admin.get("administration_time")
        if time_raw:
            meaning_map = _meaning_to_enum_key("AdministrationTimeEnum")
            key = _dr2_code_to_enum_key(str(time_raw), meaning_map)
            if key:
                resource["administration_time"] = key

        # --- Question count (NUM_* code → QuestionCountEnum key). ---
        num_raw = admin.get("question_count")
        if num_raw:
            meaning_map = _meaning_to_enum_key("QuestionCountEnum")
            key = _dr2_code_to_enum_key(str(num_raw), meaning_map)
            if key:
                resource["question_count"] = key

        # --- Readability level (FK_* code → ReadabilityLevelEnum key). ---
        fk_raw = admin.get("readability_level")
        if fk_raw:
            meaning_map = _meaning_to_enum_key("ReadabilityLevelEnum")
            key = _dr2_code_to_enum_key(str(fk_raw), meaning_map)
            if key:
                resource["readability_level"] = key

        # --- DR2 resource type (RT_* codes → DR2ResourceTypeEnum keys). ---
        # resource_type is hardcoded "survey_instrument" for schema compliance;
        # the original DR2 RT_* classification(s) are preserved here instead.
        rt_raw = admin.get("resource_type")
        if rt_raw:
            meaning_map = _meaning_to_enum_key("DR2ResourceTypeEnum")
            matched: list[str] = []
            for code in str(rt_raw).split(","):
                key = _dr2_code_to_enum_key(code.strip(), meaning_map)
                if key and key not in matched:
                    matched.append(key)
            if matched:
                resource["dr2_resource_type"] = matched

        # --- Resource type write-in (RT_WI free text → additional_data). ---
        rt_wi_val = admin.get("resource_type_write_in")
        if rt_wi_val and technical_metadata is not None:
            additional = technical_metadata.setdefault("additional_data", [])
            additional.append({"resource_type_write_in": str(rt_wi_val)})

    @staticmethod
    def _resolve_codes(
        codes: list[str],
        meaning_map: dict[str, str],
    ) -> tuple[list[str], list[str]]:
        """Resolve a list of raw DR2 codes to enum keys.

        Returns ``(matched, unmatched)`` where *matched* contains the
        human-readable enum keys and *unmatched* contains any codes that had
        no entry in *meaning_map* (e.g. write-in sentinel codes).
        """
        matched: list[str] = []
        unmatched: list[str] = []
        seen: set[str] = set()
        for code in codes:
            # Normalise to uppercase — the spreadsheet occasionally stores codes
            # in mixed case (e.g. "RP_na" instead of "RP_NA").  All DR2 codes in
            # the schema meaning: fields are uppercase, so this is always safe.
            key = meaning_map.get(code.upper())
            if key is None:
                unmatched.append(code)
            elif key not in seen:
                matched.append(key)
                seen.add(key)
        return matched, unmatched

    def _apply_taxonomy(
        self,
        source_record: dict[str, Any],
        resource: dict[str, Any],
        technical_metadata: dict[str, Any] | None,
    ) -> None:
        # --- general_or_targeted + targeted_* population slots ---
        pop_data = source_record.get("population", {})
        pop_codes = pop_data.get("values", []) if pop_data else []

        if pop_codes:
            if POP_GENERAL_CODE in pop_codes:
                # POP_GEN present → general population; targeted slots must be empty.
                resource["general_or_targeted"] = True
            else:
                # Any non-general POP code → targeted survey.
                resource["general_or_targeted"] = False

                for slot, enum_name in TARGETED_POP_SLOTS.items():
                    taxonomy_data = source_record.get(slot, {})
                    if not taxonomy_data:
                        continue
                    codes = taxonomy_data.get("values", [])
                    write_ins = taxonomy_data.get("write_in", [])
                    meaning_map = _meaning_to_enum_key(enum_name)
                    matched, unmatched = self._resolve_codes(codes, meaning_map)
                    # Write-ins are free text — record them as additional_data only.
                    unmatched.extend(write_ins)
                    if matched:
                        resource[slot] = matched
                    if unmatched and technical_metadata is not None:
                        additional = technical_metadata.setdefault("additional_data", [])
                        additional.append(
                            {f"unmapped_{slot}_labels": _unique_strings(unmatched)}
                        )

        # --- Standard taxonomy slots (event_types, exposure_agents, etc.) ---
        for slot, enum_name in TAXONOMY_ENUM_SLOTS.items():
            taxonomy_data = source_record.get(slot)
            if not taxonomy_data:
                continue
            codes = taxonomy_data.get("values", [])
            write_ins = taxonomy_data.get("write_in", [])
            meaning_map = _meaning_to_enum_key(enum_name)
            matched, unmatched = self._resolve_codes(codes, meaning_map)
            # Write-ins are free text — cannot map to a controlled enum key.
            unmatched.extend(write_ins)
            if matched:
                resource[slot] = matched
            if unmatched and technical_metadata is not None:
                additional = technical_metadata.setdefault("additional_data", [])
                additional.append(
                    {f"unmapped_{slot}_labels": _unique_strings(unmatched)}
                )
