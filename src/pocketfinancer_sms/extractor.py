"""Strict, source-grounded direct SMS extraction."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from .currency import ISO_4217_CURRENT_CODES, ISO_MINOR_UNITS, CurrencyProvenance, parse_money
from .profiles import resolve_profiles
from .types import Analysis, Candidate, Cue, Direction, EvidenceSpan


EXTRACTOR_INPUT_CONTRACT = "pocketfinancer.alert-extractor-input/2"
EXTRACTOR_CONTRACT = "pocketfinancer.alert-extractor/2"
EXTRACTOR_VALIDATION_PROFILE = "pocketfinancer.extractor-validation-profile/1"
EXTRACTOR_PROMPT = "pocketfinancer.extractor-prompt/2"
RAW_OUTPUT_UTF8_BYTE_LIMIT = 16_384
SUPPORTED_SOURCE_CHANNELS = frozenset({"sms", "app_notification", "email_notification"})

_DECLARED_MONEY = re.compile(r"(?:0|[1-9]\d*)(?:\.\d+)?\Z")
_MONEY_NUMBER = re.compile(
    r"(?<![\w,])(?:"
    r"\d{1,3}(?:\.\d{3})+,\d{1,3}"
    r"|\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?:[.,]\d{1,3})?"
    r"|(?:\d{1,3}(?:,\d{2})+,\d{3}|\d{1,3}(?:,\d{3})+)(?:\.\d+)?"
    r"|\d+(?:[.,]\d+)?"
    r")(?![\w,]|\.\d|,\d)"
)
_ACCOUNT_VPA = re.compile(r"[a-z0-9][a-z0-9._-]{1,}@[a-z0-9][a-z0-9.-]+")
_ACCOUNT_MASKED = re.compile(r"(?:[xX*\u2022-]{2,}\s*)?\d{3,8}")
_LEADING_APP_HEADER = re.compile(r"^\[(?P<app>[^\]\r\n]{1,64})\](?:\r?\n|$)")
_WALLET_HEADER_TERMS = frozenset({"google wallet", "samsung wallet", "apple wallet", "wallet tap"})
_WALLET_NON_DEBIT_CUE = re.compile(
    r"\b(?:credit|credited|refund|refunded|reversed|reversal|cashback|received|deposited|declined|failed|rejected)\b",
    re.IGNORECASE,
)
_DOLLAR_CURRENCIES = frozenset({"USD", "AUD", "CAD", "SGD", "HKD", "NZD", "MXN", "TWD"})
_YEN_YUAN_CURRENCIES = frozenset({"JPY", "CNY"})
_KRONA_CURRENCIES = frozenset({"SEK", "NOK", "DKK"})


class ExtractionValidationError(ValueError):
    """A stable, display-independent extractor validation failure."""

    def __init__(self, reason_code: str) -> None:
        self.reason_code = reason_code
        super().__init__(reason_code)


class _DuplicateJsonKeyError(ValueError):
    pass


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise _DuplicateJsonKeyError(key)
        value[key] = item
    return value


def _reject_json_constant(value: str) -> None:
    raise ValueError(value)


def _has_surrogates(value: str) -> bool:
    return any(0xD800 <= ord(char) <= 0xDFFF for char in value)


def _find_all_occurrences(source: str, text: str) -> list[int]:
    occurrences: list[int] = []
    search_from = 0
    while True:
        found = source.find(text, search_from)
        if found == -1:
            return occurrences
        occurrences.append(found)
        search_from = found + 1


def _collapse_whitespace_and_casefold_with_map(
    source: str,
) -> tuple[str, list[tuple[int, int]]]:
    """Collapse internal whitespace runs and casefold per scalar, tracking source bounds."""

    collapsed: list[str] = []
    span_map: list[tuple[int, int]] = []
    pending_ws_start: int | None = None
    for index, char in enumerate(source):
        if char.isspace():
            if collapsed and pending_ws_start is None:
                pending_ws_start = index
            continue
        if pending_ws_start is not None:
            collapsed.append(" ")
            span_map.append((pending_ws_start, index))
            pending_ws_start = None
        for folded_char in char.casefold():
            collapsed.append(folded_char)
            span_map.append((index, index + 1))
    return "".join(collapsed), span_map


def _find_flexible_occurrences(source: str, text: str) -> list[tuple[int, int]]:
    """Find case-insensitive, whitespace-collapsed occurrences mapped to original scalar spans."""

    collapsed_target = " ".join(text.split()).casefold()
    if not collapsed_target:
        return []
    collapsed_source, span_map = _collapse_whitespace_and_casefold_with_map(source)
    occurrences: list[tuple[int, int]] = []
    search_from = 0
    target_len = len(collapsed_target)
    source_len = len(collapsed_source)
    while True:
        found = collapsed_source.find(collapsed_target, search_from)
        if found == -1:
            return occurrences
        match_end = found + target_len
        splits_scalar = (found > 0 and span_map[found] == span_map[found - 1]) or (
            match_end < source_len and span_map[match_end - 1] == span_map[match_end]
        )
        if not splits_scalar:
            occurrences.append((span_map[found][0], span_map[match_end - 1][1]))
        search_from = found + 1


def _validate_evidence_shape(value: Any, source: str) -> tuple[int, int, str]:
    if not isinstance(value, dict) or set(value) != {
        "start_scalar",
        "end_scalar",
        "text",
    }:
        raise ExtractionValidationError("extractor_evidence_invalid")
    start_scalar = value["start_scalar"]
    end_scalar = value["end_scalar"]
    text = value["text"]
    if (
        isinstance(start_scalar, bool)
        or isinstance(end_scalar, bool)
        or not isinstance(start_scalar, int)
        or not isinstance(end_scalar, int)
    ):
        raise ExtractionValidationError("extractor_evidence_out_of_bounds")
    if not isinstance(text, str) or _has_surrogates(text):
        raise ExtractionValidationError("extractor_evidence_mismatch")
    if _has_surrogates(source):
        raise ExtractionValidationError("extractor_evidence_out_of_bounds")
    return start_scalar, end_scalar, text


@dataclass(frozen=True, slots=True)
class SourceSpan:
    """A zero-based, half-open Unicode-scalar source selection."""

    start_scalar: int
    end_scalar: int
    text: str

    @classmethod
    def from_source(cls, source: str, start_scalar: int, end_scalar: int) -> "SourceSpan":
        if (
            isinstance(start_scalar, bool)
            or isinstance(end_scalar, bool)
            or not isinstance(start_scalar, int)
            or not isinstance(end_scalar, int)
            or start_scalar < 0
            or end_scalar <= start_scalar
            or end_scalar > len(source)
            or _has_surrogates(source)
        ):
            raise ExtractionValidationError("extractor_evidence_out_of_bounds")
        return cls(start_scalar, end_scalar, source[start_scalar:end_scalar])

    @classmethod
    def from_payload(
        cls, value: Any, source: str, *, strict_coordinates: bool = False
    ) -> "SourceSpan":
        if strict_coordinates:
            if not isinstance(value, dict) or set(value) != {
                "start_scalar",
                "end_scalar",
                "text",
            }:
                raise ExtractionValidationError("extractor_evidence_invalid")
            start_scalar = value["start_scalar"]
            end_scalar = value["end_scalar"]
            text = value["text"]
            expected = cls.from_source(source, start_scalar, end_scalar)
            if not isinstance(text, str) or text != expected.text:
                raise ExtractionValidationError("extractor_evidence_mismatch")
            return expected
        start_scalar, end_scalar, text = _validate_evidence_shape(value, source)
        if not text:
            raise ExtractionValidationError("extractor_evidence_mismatch")
        if (
            0 <= start_scalar < end_scalar <= len(source)
            and source[start_scalar:end_scalar] == text
        ):
            return cls(start_scalar, end_scalar, text)
        occurrences = _find_all_occurrences(source, text)
        if occurrences:
            if len(occurrences) == 1 or start_scalar < 0:
                occ_start = occurrences[0]
            else:
                occ_start = min(occurrences, key=lambda occ: (abs(occ - start_scalar), occ))
            return cls(occ_start, occ_start + len(text), text)
        flex_occurrences = _find_flexible_occurrences(source, text)
        if not flex_occurrences:
            raise ExtractionValidationError("extractor_evidence_mismatch")
        if len(flex_occurrences) == 1 or start_scalar < 0:
            orig_start, orig_end = flex_occurrences[0]
        else:
            orig_start, orig_end = min(
                flex_occurrences, key=lambda pair: (abs(pair[0] - start_scalar), pair[0], pair[1])
            )
        return cls(orig_start, orig_end, source[orig_start:orig_end])

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class NormalizedExtraction:
    minor_units: int
    currency: str
    direction: Direction
    account_reference: str | None
    counterparty: str | None
    amount_span: SourceSpan
    direction_span: SourceSpan
    account_span: SourceSpan | None
    counterparty_span: SourceSpan | None


def format_canonical_alert_text(
    body: str,
    *,
    source_channel: str = "sms",
    source_app_display_name: str | None = None,
    title: str | None = None,
) -> str:
    """Format an SMS or notification into canonical UTF-8 text with exact scalar offsets."""

    if source_channel not in SUPPORTED_SOURCE_CHANNELS:
        raise ValueError(f"unsupported source_channel: {source_channel!r}")
    if source_channel == "sms":
        return body
    app_name = (source_app_display_name or "").strip()
    if not app_name:
        raise ValueError("notification source_app_display_name is required")
    clean_body = body.strip()
    clean_title = (title or "").strip()
    lines = [f"[{app_name}]"]
    if clean_title and clean_title != app_name and clean_title != clean_body:
        lines.append(clean_title)
    if clean_body:
        lines.append(clean_body)
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class ExtractionResult:
    decision: str
    transaction: NormalizedExtraction | None = None

    def __post_init__(self) -> None:
        if self.decision not in {"none", "abstain", "posted"}:
            raise ValueError("unsupported extraction decision")
        if (self.decision == "posted") != (self.transaction is not None):
            raise ValueError("extraction decision and transaction are inconsistent")


@dataclass(frozen=True, slots=True)
class ExtractorFieldEvidence:
    """One independently grounded Review field with explicit provenance."""

    field: str
    source_span: SourceSpan
    normalized_value: Any | None
    validation_state: str
    originating_stage: str
    origin: str = "slm"

    def __post_init__(self) -> None:
        if self.field not in {"amount", "direction", "account", "counterparty"}:
            raise ValueError("extractor field identity is unsupported")
        if self.validation_state not in {"valid", "grounded_only", "suggestion"}:
            raise ValueError("extractor field validation state is unsupported")
        if self.originating_stage not in {
            "analysis_advisory",
            "extractor_validation",
            "normalization",
            "account_resolution",
        }:
            raise ValueError("extractor field stage is unsupported")
        if self.origin not in {"slm", "advisory_analyzer"}:
            raise ValueError("extractor field origin is unsupported")
        if self.origin == "slm" and self.validation_state == "suggestion":
            raise ValueError("SLM evidence cannot be labeled as an analyzer suggestion")
        if self.origin == "advisory_analyzer" and self.validation_state != "suggestion":
            raise ValueError("analyzer evidence must remain a labeled suggestion")

    def to_dict(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "source_span": self.source_span.to_dict(),
            "normalized_value": self.normalized_value,
            "validation_state": self.validation_state,
            "originating_stage": self.originating_stage,
            "origin": self.origin,
        }


def build_extractor_input(
    source: str,
    analysis: Analysis,
    *,
    sender_family: str,
    primary_currency: str,
    enabled_profile_ids: tuple[str, ...] | list[str],
    source_channel: str = "sms",
    source_app_id: str | None = None,
    source_app_display_name: str | None = None,
) -> dict[str, Any]:
    """Build one direct request containing optional advisory analyzer evidence."""

    if not isinstance(source, str) or not source:
        raise ValueError("extractor source must be a nonempty string")
    if analysis.contract not in {
        "pocketfinancer.sms-analysis/2",
        "pocketfinancer.alert-analysis/3",
    }:
        raise ValueError("extractor requires sms-analysis/2 or alert-analysis/3 advisory provenance")
    if hashlib.sha256(source.encode("utf-8")).hexdigest() != analysis.source_fingerprint:
        raise ValueError("extractor source does not match the current analysis")
    if primary_currency not in ISO_MINOR_UNITS:
        raise ValueError("extractor primary currency is unsupported")
    profile_ids = tuple(enabled_profile_ids)
    resolve_profiles(profile_ids)
    if not isinstance(sender_family, str) or not sender_family.strip():
        raise ValueError("extractor sender family is required")
    if source_channel not in SUPPORTED_SOURCE_CHANNELS:
        raise ValueError("extractor source channel is unsupported")
    if source_app_id is not None and (not isinstance(source_app_id, str) or not source_app_id.strip()):
        raise ValueError("extractor source_app_id must be nonempty or null")
    if source_app_display_name is not None and (
        not isinstance(source_app_display_name, str) or not source_app_display_name.strip()
    ):
        raise ValueError("extractor source_app_display_name must be nonempty or null")

    evidence = [
        _candidate_advisory(item, analysis.contract) for item in analysis.candidates
    ]
    evidence.extend(_cue_advisory(item, analysis.contract) for item in analysis.cues)
    return {
        "contract": EXTRACTOR_INPUT_CONTRACT,
        "output_contract": EXTRACTOR_CONTRACT,
        "message": source,
        "sender_family": sender_family,
        "source_channel": source_channel,
        "source_app_id": source_app_id,
        "source_app_display_name": source_app_display_name,
        "primary_currency": primary_currency,
        "enabled_profile_ids": list(profile_ids),
        "advisory_evidence": evidence,
        "output_rules": {
            "one_json_document": True,
            "decisions": ["none", "abstain", "posted"],
            "posted_required_fields": ["amount", "direction", "account", "counterparty"],
            "source_spans": "zero_based_half_open_unicode_scalars",
            "transaction_time_forbidden": True,
        },
    }


def parse_and_normalize_extraction(
    raw_output: str,
    source: str,
    *,
    primary_currency: str,
    enabled_profile_ids: tuple[str, ...] | list[str],
    strict_span_coordinates: bool = False,
) -> ExtractionResult:
    """Parse exactly one output document, validate spans, then normalize semantics."""

    payload = _decode_single_extractor_document(raw_output)
    if not isinstance(payload, dict):
        raise ExtractionValidationError("extractor_output_not_object")
    decision = payload.get("decision")
    if not isinstance(decision, str):
        raise ExtractionValidationError("extractor_decision_type_invalid")
    if decision in {"none", "abstain"}:
        if set(payload) != {"decision"}:
            raise ExtractionValidationError("extractor_non_posted_extra_fields")
        return ExtractionResult(decision)
    if decision != "posted":
        raise ExtractionValidationError("extractor_unknown_decision")

    expected = {"decision", "amount", "direction", "account", "counterparty"}
    if set(payload) != expected:
        missing = expected - set(payload)
        if "amount" in missing:
            raise ExtractionValidationError("extractor_missing_amount")
        if "direction" in missing:
            raise ExtractionValidationError("extractor_missing_direction")
        if "account" in missing:
            raise ExtractionValidationError("extractor_missing_account")
        raise ExtractionValidationError("extractor_posted_field_set_invalid")

    amount_value, amount_span = _field(
        payload["amount"],
        "value",
        source,
        "amount",
        strict_coordinates=strict_span_coordinates,
    )
    amount_currency = _required_string(payload["amount"], "currency", "extractor_currency_invalid")
    direction_value, direction_span = _field(
        payload["direction"],
        "value",
        source,
        "direction",
        strict_coordinates=strict_span_coordinates,
    )
    account_value, account_span = _nullable_account(
        payload["account"],
        source,
        strict_coordinates=strict_span_coordinates,
    )
    counterparty_value, counterparty_span = _nullable_counterparty(
        payload["counterparty"],
        source,
        strict_coordinates=strict_span_coordinates,
    )

    profile_ids = tuple(enabled_profile_ids)
    profiles = resolve_profiles(profile_ids)
    if primary_currency not in ISO_MINOR_UNITS:
        raise ExtractionValidationError("extractor_currency_invalid")
    currency = amount_currency.upper()
    if amount_currency != currency or currency not in ISO_MINOR_UNITS:
        raise ExtractionValidationError("extractor_currency_invalid")
    _validate_currency_grounding(amount_span.text, currency, primary_currency, profiles)
    minor_units = _normalize_money(amount_span.text, amount_value, currency)
    try:
        direction = Direction(direction_value)
    except ValueError as exc:
        raise ExtractionValidationError("extractor_direction_invalid") from exc
    if not _direction_is_grounded(direction, direction_span.text, source):
        raise ExtractionValidationError("extractor_direction_invalid")
    normalized_account: str | None = None
    if account_span is not None:
        assert account_value is not None
        normalized_account = _normalize_grounded_account(account_span, account_value, source)
        if not normalized_account:
            raise ExtractionValidationError("extractor_account_reference_invalid")
    normalized_counterparty = None
    if counterparty_span is not None:
        normalized_counterparty = normalize_counterparty(counterparty_span.text)
        if (
            not normalized_counterparty
            or normalize_counterparty(counterparty_value or "") != normalized_counterparty
        ):
            raise ExtractionValidationError("extractor_counterparty_invalid")

    return ExtractionResult(
        "posted",
        NormalizedExtraction(
            minor_units=minor_units,
            currency=currency,
            direction=direction,
            account_reference=normalized_account,
            counterparty=normalized_counterparty,
            amount_span=amount_span,
            direction_span=direction_span,
            account_span=account_span,
            counterparty_span=counterparty_span,
        ),
    )


def collect_grounded_extractor_fields(
    raw_output: str,
    source: str,
    *,
    primary_currency: str,
    enabled_profile_ids: tuple[str, ...] | list[str],
    strict_span_coordinates: bool = False,
) -> tuple[ExtractorFieldEvidence, ...]:
    """Retain independently grounded fields without repairing an invalid result.

    Only a strictly decoded single JSON document is inspected. The complete
    extractor result remains invalid; later semantic failures are represented as
    ``grounded_only`` and never promoted to normalized model output.
    """

    try:
        payload = _decode_single_extractor_document(raw_output)
    except ExtractionValidationError:
        return ()
    if not isinstance(payload, dict) or payload.get("decision") != "posted":
        return ()

    try:
        profiles = resolve_profiles(tuple(enabled_profile_ids))
    except ValueError:
        profiles = None
    fields: list[ExtractorFieldEvidence] = []

    try:
        amount_value, amount_span = _field(
            payload.get("amount"),
            "value",
            source,
            "amount",
            strict_coordinates=strict_span_coordinates,
        )
    except ExtractionValidationError:
        pass
    else:
        normalized_amount: dict[str, Any] | None = None
        try:
            if profiles is None:
                raise ExtractionValidationError("extractor_currency_invalid")
            amount_currency = _required_string(
                payload["amount"], "currency", "extractor_currency_invalid"
            )
            currency = amount_currency.upper()
            if (
                amount_currency != currency
                or currency not in ISO_MINOR_UNITS
                or primary_currency not in ISO_MINOR_UNITS
            ):
                raise ExtractionValidationError("extractor_currency_invalid")
            _validate_currency_grounding(amount_span.text, currency, primary_currency, profiles)
            normalized_amount = {
                "minor_units": _normalize_money(amount_span.text, amount_value, currency),
                "currency": currency,
            }
        except ExtractionValidationError:
            pass
        fields.append(
            ExtractorFieldEvidence(
                "amount",
                amount_span,
                normalized_amount,
                "valid" if normalized_amount is not None else "grounded_only",
                "normalization" if normalized_amount is not None else "extractor_validation",
            )
        )

    try:
        direction_value, direction_span = _field(
            payload.get("direction"),
            "value",
            source,
            "direction",
            strict_coordinates=strict_span_coordinates,
        )
    except ExtractionValidationError:
        pass
    else:
        normalized_direction: str | None = None
        try:
            direction = Direction(direction_value)
            if not _direction_is_grounded(direction, direction_span.text, source):
                raise ExtractionValidationError("extractor_direction_invalid")
            normalized_direction = direction.value
        except (ExtractionValidationError, ValueError):
            pass
        fields.append(
            ExtractorFieldEvidence(
                "direction",
                direction_span,
                normalized_direction,
                "valid" if normalized_direction is not None else "grounded_only",
                "normalization" if normalized_direction is not None else "extractor_validation",
            )
        )

    try:
        account_value, account_span = _nullable_account(
            payload.get("account"),
            source,
            strict_coordinates=strict_span_coordinates,
        )
    except ExtractionValidationError:
        pass
    else:
        if account_span is not None:
            assert account_value is not None
            normalized_account = _normalize_grounded_account(account_span, account_value, source)
            fields.append(
                ExtractorFieldEvidence(
                    "account",
                    account_span,
                    normalized_account or None,
                    "valid" if normalized_account else "grounded_only",
                    "normalization" if normalized_account else "extractor_validation",
                )
            )

    try:
        counterparty_value, counterparty_span = _nullable_counterparty(
            payload.get("counterparty"),
            source,
            strict_coordinates=strict_span_coordinates,
        )
    except ExtractionValidationError:
        pass
    else:
        if counterparty_span is not None:
            normalized_counterparty = normalize_counterparty(counterparty_span.text)
            if normalize_counterparty(counterparty_value or "") != normalized_counterparty:
                normalized_counterparty = ""
            fields.append(
                ExtractorFieldEvidence(
                    "counterparty",
                    counterparty_span,
                    normalized_counterparty or None,
                    "valid" if normalized_counterparty else "grounded_only",
                    "normalization" if normalized_counterparty else "extractor_validation",
                )
            )

    return tuple(fields)


def _decode_single_extractor_document(raw_output: str) -> Any:
    if not isinstance(raw_output, str):
        raise ExtractionValidationError("extractor_malformed_json")
    try:
        raw_output_size = len(raw_output.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise ExtractionValidationError("extractor_malformed_json") from exc
    if raw_output_size > RAW_OUTPUT_UTF8_BYTE_LIMIT:
        raise ExtractionValidationError("runtime_output_truncated")
    decoder = json.JSONDecoder(
        object_pairs_hook=_reject_duplicate_json_keys,
        parse_constant=_reject_json_constant,
    )
    document_start = len(raw_output) - len(raw_output.lstrip())
    try:
        payload, document_end = decoder.raw_decode(raw_output, document_start)
    except _DuplicateJsonKeyError as exc:
        raise ExtractionValidationError("extractor_duplicate_json_key") from exc
    except (json.JSONDecodeError, ValueError) as exc:
        raise ExtractionValidationError("extractor_malformed_json") from exc
    if raw_output[document_end:].strip():
        raise ExtractionValidationError("extractor_extra_content")
    return payload


def normalize_account_reference(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).strip().casefold()
    vpa = _ACCOUNT_VPA.search(normalized)
    if vpa:
        return vpa.group(0)
    matches = list(_ACCOUNT_MASKED.finditer(normalized))
    if len(matches) != 1:
        return ""
    digits = "".join(char for char in matches[0].group(0) if char.isdecimal())
    return digits if 3 <= len(digits) <= 8 else ""


def normalize_counterparty(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).strip().casefold()
    normalized = " ".join(normalized.split())
    return normalized if normalized and len(normalized) <= 256 else ""


def _candidate_advisory(candidate: Candidate, analyzer_version: str) -> dict[str, Any]:
    return {
        "kind": candidate.kind.value,
        "source_span": _legacy_span(candidate.evidence),
        "clause": candidate.clause_id,
        "suggested_interpretation": candidate.value,
        "provenance": {
            "candidate_id": candidate.candidate_id,
            "analyzer_kind": "candidate",
        },
        "analyzer_version": analyzer_version,
    }


def _cue_advisory(cue: Cue, analyzer_version: str) -> dict[str, Any]:
    return {
        "kind": cue.kind,
        "source_span": _legacy_span(cue.evidence),
        "clause": cue.clause_id,
        "suggested_interpretation": {"reason_code": cue.reason_code},
        "provenance": {"cue_id": cue.cue_id, "analyzer_kind": "cue"},
        "analyzer_version": analyzer_version,
    }


def _legacy_span(evidence: EvidenceSpan | None) -> dict[str, Any] | None:
    if evidence is None:
        return None
    return SourceSpan(evidence.start_char, evidence.end_char, evidence.text).to_dict()


_FIELD_INVALID_REASONS = {
    "amount": "extractor_amount_invalid",
    "direction": "extractor_direction_invalid",
    "account": "extractor_account_reference_invalid",
}


def _field(
    value: Any,
    value_key: str,
    source: str,
    field: str,
    *,
    strict_coordinates: bool = False,
) -> tuple[str, SourceSpan]:
    expected = {value_key, "evidence"}
    if field == "amount":
        expected.add("currency")
    reason = _FIELD_INVALID_REASONS.get(field, f"extractor_{field}_invalid")
    if not isinstance(value, dict) or set(value) != expected:
        raise ExtractionValidationError(reason)
    field_value = _required_string(value, value_key, reason)
    return field_value, SourceSpan.from_payload(
        value["evidence"], source, strict_coordinates=strict_coordinates
    )


def _required_string(value: Any, key: str, reason: str) -> str:
    if not isinstance(value, dict) or not isinstance(value.get(key), str) or not value[key]:
        raise ExtractionValidationError(reason)
    return value[key]


def _reconcile_account_span(
    account_ref: str,
    start_scalar: int,
    end_scalar: int,
    source: str,
) -> SourceSpan | None:
    normalized_ref = normalize_account_reference(account_ref)
    if not normalized_ref:
        return None
    try:
        reconciled = SourceSpan.from_payload(
            {"start_scalar": start_scalar, "end_scalar": end_scalar, "text": account_ref},
            source,
            strict_coordinates=False,
        )
    except ExtractionValidationError:
        return None
    if normalize_account_reference(reconciled.text) != normalized_ref:
        return None
    return reconciled


def _nullable_account(
    value: Any,
    source: str,
    *,
    strict_coordinates: bool = False,
) -> tuple[str | None, SourceSpan | None]:
    if value is None:
        return None, None
    return _account_field(value, source, strict_coordinates=strict_coordinates)


def _normalize_app_header_token(value: str) -> str:
    stripped = unicodedata.normalize("NFKC", value).strip()
    if stripped.startswith("[") and stripped.endswith("]"):
        stripped = stripped[1:-1]
    return " ".join(stripped.casefold().split())


def _normalize_grounded_account(
    account_span: SourceSpan, account_value: str, source: str
) -> str:
    normalized_account = normalize_account_reference(account_span.text)
    if normalized_account and normalize_account_reference(account_value) == normalized_account:
        return normalized_account
    header_match = _LEADING_APP_HEADER.match(source)
    if header_match is None:
        return ""
    header_end = header_match.end("app") + 1
    if account_span.start_scalar < 0 or account_span.end_scalar > header_end:
        return ""
    header_app = _normalize_app_header_token(header_match.group("app"))
    span_app = _normalize_app_header_token(account_span.text)
    value_app = _normalize_app_header_token(account_value)
    if header_app and span_app == header_app and value_app == header_app:
        return f"app:{header_app}"
    return ""


def _account_field(
    value: Any,
    source: str,
    *,
    strict_coordinates: bool = False,
) -> tuple[str, SourceSpan]:
    if not isinstance(value, dict) or set(value) != {"reference", "evidence"}:
        raise ExtractionValidationError("extractor_account_reference_invalid")
    account_ref = _required_string(value, "reference", "extractor_account_reference_invalid")
    if strict_coordinates:
        return account_ref, SourceSpan.from_payload(
            value["evidence"], source, strict_coordinates=True
        )
    start_scalar, end_scalar, ev_text = _validate_evidence_shape(value["evidence"], source)
    if not ev_text:
        reconciled = _reconcile_account_span(account_ref, start_scalar, end_scalar, source)
        if reconciled is not None:
            return account_ref, reconciled
        raise ExtractionValidationError("extractor_evidence_mismatch")
    try:
        span = SourceSpan.from_payload(value["evidence"], source, strict_coordinates=False)
    except ExtractionValidationError as exc:
        if exc.reason_code == "extractor_evidence_mismatch" and not normalize_account_reference(
            ev_text
        ):
            reconciled = _reconcile_account_span(account_ref, start_scalar, end_scalar, source)
            if reconciled is not None:
                return account_ref, reconciled
        raise
    if not normalize_account_reference(span.text):
        reconciled = _reconcile_account_span(account_ref, start_scalar, end_scalar, source)
        if reconciled is not None:
            return account_ref, reconciled
    return account_ref, span


def _nullable_counterparty(
    value: Any,
    source: str,
    *,
    strict_coordinates: bool = False,
) -> tuple[str | None, SourceSpan | None]:
    if value is None:
        return None, None
    if not isinstance(value, dict) or set(value) != {"value", "evidence"}:
        raise ExtractionValidationError("extractor_counterparty_invalid")
    text = value.get("value")
    if not isinstance(text, str):
        raise ExtractionValidationError("extractor_counterparty_invalid")
    if strict_coordinates:
        if not text:
            raise ExtractionValidationError("extractor_counterparty_invalid")
        return text, SourceSpan.from_payload(
            value["evidence"], source, strict_coordinates=True
        )
    start_scalar, end_scalar, ev_text = _validate_evidence_shape(value["evidence"], source)
    if not text:
        return None, None
    norm_val = normalize_counterparty(text)
    if not ev_text:
        raise ExtractionValidationError("extractor_evidence_mismatch")
    try:
        span = SourceSpan.from_payload(value["evidence"], source, strict_coordinates=False)
    except ExtractionValidationError as exc:
        if (
            exc.reason_code == "extractor_evidence_mismatch"
            and norm_val
            and _find_flexible_occurrences(ev_text, text)
        ):
            reconciled = SourceSpan.from_payload(
                {"start_scalar": start_scalar, "end_scalar": end_scalar, "text": text},
                source,
                strict_coordinates=False,
            )
            return text, reconciled
        raise
    norm_span = normalize_counterparty(span.text)
    if norm_span and norm_val == norm_span:
        return text, span
    if norm_val:
        rel_matches = _find_flexible_occurrences(span.text, text)
        if rel_matches:
            rel_start, rel_end = rel_matches[0]
            tight_start = span.start_scalar + rel_start
            tight_end = span.start_scalar + rel_end
            return text, SourceSpan(tight_start, tight_end, source[tight_start:tight_end])
    return text, span


def _marker_present(normalized: str, marker: str) -> bool:
    folded = marker.casefold()
    if not any(char.isalpha() for char in folded):
        return folded in normalized
    # Word-boundary alphabetic markers (for example, "rs" / "rs." / "inr")
    # so substrings inside words like "dollars" or "transfers" never match.
    return (
        re.search(rf"(?<![^\W\d_]){re.escape(folded)}(?![^\W\d_])", normalized)
        is not None
    )


def _validate_currency_grounding(
    evidence: str, currency: str, primary_currency: str, profiles: tuple[Any, ...]
) -> None:
    normalized = unicodedata.normalize("NFKC", evidence).casefold()
    codes = {match.group(0).upper() for match in re.finditer(r"\b[A-Za-z]{3}\b", normalized)}
    real_codes = codes & ISO_4217_CURRENT_CODES
    if real_codes and real_codes != {currency}:
        raise ExtractionValidationError("extractor_currency_invalid")
    marker_currencies = {
        code
        for profile in profiles
        for code, markers in profile.explicit_markers.items()
        if any(_marker_present(normalized, marker) for marker in markers)
    }
    if marker_currencies and marker_currencies != {currency}:
        raise ExtractionValidationError("extractor_currency_invalid")
    if not real_codes and not marker_currencies:
        if "$" in normalized:
            allowed = {primary_currency} if primary_currency in _DOLLAR_CURRENCIES else {"USD"}
            if currency not in allowed:
                raise ExtractionValidationError("extractor_currency_invalid")
            return
        if "¥" in normalized:
            allowed = {primary_currency} if primary_currency in _YEN_YUAN_CURRENCIES else {"JPY"}
            if currency not in allowed:
                raise ExtractionValidationError("extractor_currency_invalid")
            return
        if re.search(r"(?<![^\W\d_])kr(?![^\W\d_])", normalized):
            if primary_currency not in _KRONA_CURRENCIES or currency != primary_currency:
                raise ExtractionValidationError("extractor_currency_invalid")
            return
        if currency != primary_currency:
            raise ExtractionValidationError("extractor_currency_invalid")


def _normalize_money(evidence: str, declared_value: str, currency: str) -> int:
    if _DECLARED_MONEY.fullmatch(declared_value) is None:
        raise ExtractionValidationError("extractor_amount_invalid")
    normalized = unicodedata.normalize("NFKC", evidence)
    numbers = [match.group(0) for match in _MONEY_NUMBER.finditer(normalized)]
    if len(numbers) != 1:
        raise ExtractionValidationError("extractor_amount_invalid")
    try:
        grounded = parse_money(
            numbers[0], currency=currency, provenance=CurrencyProvenance.EXPLICIT_CODE
        )
        declared = parse_money(
            declared_value, currency=currency, provenance=CurrencyProvenance.EXPLICIT_CODE
        )
    except ValueError as exc:
        raise ExtractionValidationError("extractor_amount_invalid") from exc
    if grounded.minor_units != declared.minor_units:
        raise ExtractionValidationError("extractor_amount_value_disagreement")
    return grounded.minor_units


APPLE_FLAT_FIELDS = (
    "decision",
    "amountValue",
    "amountCurrency",
    "amountStart",
    "amountEnd",
    "amountText",
    "directionValue",
    "directionStart",
    "directionEnd",
    "directionText",
    "accountReference",
    "accountStart",
    "accountEnd",
    "accountText",
    "counterpartyValue",
    "counterpartyStart",
    "counterpartyEnd",
    "counterpartyText",
)
_APPLE_FLAT_STRING_FIELDS = frozenset(
    key for key in APPLE_FLAT_FIELDS if not key.endswith(("Start", "End"))
)


def project_apple_fm_flat_output(value: Mapping[str, Any]) -> dict[str, Any]:
    """Project an Apple Foundation Models flat guided response into extractor JSON."""

    if not isinstance(value, Mapping) or set(value) != set(APPLE_FLAT_FIELDS):
        raise ValueError("Apple guided response fields are invalid")
    for key in APPLE_FLAT_FIELDS:
        item = value[key]
        if key in _APPLE_FLAT_STRING_FIELDS:
            if not isinstance(item, str):
                raise ValueError("Apple guided response field type is invalid")
        elif isinstance(item, bool) or not isinstance(item, int):
            raise ValueError("Apple guided response offset type is invalid")
    decision = value["decision"]
    if decision not in {"none", "abstain", "posted"}:
        raise ValueError("Apple guided response decision is invalid")
    if decision != "posted":
        if any(
            value[key] != ("" if key in _APPLE_FLAT_STRING_FIELDS else 0)
            for key in APPLE_FLAT_FIELDS[1:]
        ):
            raise ValueError("Apple non-posted response has extraction fields")
        return {"decision": decision}

    def evidence(prefix: str) -> dict[str, Any]:
        return {
            "start_scalar": value[f"{prefix}Start"],
            "end_scalar": value[f"{prefix}End"],
            "text": value[f"{prefix}Text"],
        }

    account_empty = (
        value["accountReference"] == ""
        and value["accountText"] == ""
        and value["accountStart"] == 0
        and value["accountEnd"] == 0
    )
    counterparty_empty = (
        value["counterpartyValue"] == ""
        and value["counterpartyText"] == ""
        and value["counterpartyStart"] == 0
        and value["counterpartyEnd"] == 0
    )
    return {
        "decision": "posted",
        "amount": {
            "value": value["amountValue"],
            "currency": value["amountCurrency"],
            "evidence": evidence("amount"),
        },
        "direction": {"value": value["directionValue"], "evidence": evidence("direction")},
        "account": (
            None
            if account_empty
            else {"reference": value["accountReference"], "evidence": evidence("account")}
        ),
        "counterparty": (
            None
            if counterparty_empty
            else {"value": value["counterpartyValue"], "evidence": evidence("counterparty")}
        ),
    }


def _direction_is_grounded(direction: Direction, evidence: str, source: str = "") -> bool:
    normalized = " ".join(unicodedata.normalize("NFKC", evidence).casefold().split())
    stripped_brackets = normalized.strip("[]").strip()
    if (
        direction == Direction.DEBIT
        and stripped_brackets in _WALLET_HEADER_TERMS
        and not _WALLET_NON_DEBIT_CUE.search(source)
    ):
        return True
    terms = {
        Direction.DEBIT: (
            "debit",
            "debited",
            "deducted",
            "withdrawn",
            "spent",
            "paid",
            "charge",
            "charged",
            "sent",
            "txn",
            "transaction",
            "payment",
            "transfer",
            "transferred",
            "purchase",
            "purchased",
            "autopaid",
            "without otp",
            "dr",
            "used",
        ),
        Direction.CREDIT: (
            "credit",
            "credited",
            "deposited",
            "deposit",
            "received",
            "refunded",
            "refund",
            "reversed",
            "reversal",
            "cr",
            "cashback",
            "adjusted",
        ),
    }
    return any(re.search(rf"\b{re.escape(term)}\b", normalized) for term in terms[direction])
