"""Tests for strict direct extraction, grounding, account resolution, duplicates, and coordinator."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace

import pytest

from pocketfinancer_sms.account_resolution import (
    DUPLICATE_WINDOW_MS,
    AccountCatalogEntry,
    DuplicateStatus,
    RecentTransactionRecord,
    ResolutionStatus,
    assess_duplicate,
    is_within_duplicate_window,
    resolve_account,
    transaction_fingerprint,
)
from pocketfinancer_sms.analyzer import ANALYSIS_CONTRACT_V2, DeterministicSmsAnalyzer
from pocketfinancer_sms.currency import CurrencyContext
from pocketfinancer_sms.extractor import (
    APPLE_FLAT_FIELDS,
    RAW_OUTPUT_UTF8_BYTE_LIMIT,
    ExtractionResult,
    ExtractionValidationError,
    ExtractorFieldEvidence,
    SourceSpan,
    build_extractor_input,
    collect_grounded_extractor_fields,
    normalize_account_reference,
    normalize_counterparty,
    parse_and_normalize_extraction,
    project_apple_fm_flat_output,
)
from pocketfinancer_sms.processing import (
    CancellationToken,
    ExtractionCoordinator,
    PersistenceContext,
    RuntimeTruncatedError,
    RuntimeUnavailableError,
    evaluate_persistence,
)
from pocketfinancer_sms.types import GateResult, TimestampProvenance


CONFIG_HASH = "a" * 64
RECEIVED_AT = 1_700_000_000_000
BASE_SOURCE = "INR 1,250.00 was debited from account XX1234."
APPLE_STRING_FIELDS = frozenset(
    key for key in APPLE_FLAT_FIELDS if not key.endswith(("Start", "End"))
)


def _analyzer() -> DeterministicSmsAnalyzer:
    return DeterministicSmsAnalyzer(
        CurrencyContext("INR", ("core-en", "india")),
        analysis_contract=ANALYSIS_CONTRACT_V2,
    )


def _analysis(source: str):
    return _analyzer().analyze(
        source,
        operation_id="synthetic-extractor",
        operation_config_hash=CONFIG_HASH,
        source_timestamp_epoch_ms=RECEIVED_AT,
        source_timestamp_provenance=TimestampProvenance.PLATFORM_RECEIVED,
    )


def _span(source: str, text: str) -> dict[str, object]:
    start = source.index(text)
    return {"start_scalar": start, "end_scalar": start + len(text), "text": text}


def _posted_dict(
    source: str = BASE_SOURCE,
    *,
    amount_text: str = "INR 1,250.00",
    amount_value: str = "1250.00",
    currency: str = "INR",
    direction_text: str = "debited",
    direction_value: str = "debit",
    account_text: str = "XX1234",
    account_ref: str | None = None,
    counterparty: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        "decision": "posted",
        "amount": {
            "value": amount_value,
            "currency": currency,
            "evidence": _span(source, amount_text),
        },
        "direction": {
            "value": direction_value,
            "evidence": _span(source, direction_text),
        },
        "account": {
            "reference": account_ref if account_ref is not None else account_text,
            "evidence": _span(source, account_text),
        },
        "counterparty": counterparty,
    }


def _posted(source: str = BASE_SOURCE, *, amount: str = "INR 1,250.00", account: str = "XX1234") -> str:
    return json.dumps(_posted_dict(source, amount_text=amount, account_text=account))


def _coordinator(
    model,
    *,
    catalog=(),
    apply_prefilter: bool = True,
    strict_span_coordinates: bool = False,
) -> ExtractionCoordinator:
    return ExtractionCoordinator(
        _analyzer(),
        model,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
        account_catalog=tuple(catalog),
        apply_prefilter=apply_prefilter,
        strict_span_coordinates=strict_span_coordinates,
    )


def _process(coordinator: ExtractionCoordinator, source: str, **kwargs):
    return coordinator.process(
        source=source,
        raw_sender="AD-SYNTH1",
        operation_id="11111111-1111-4111-8111-111111111111",
        operation_config_hash=CONFIG_HASH,
        received_at_epoch_ms=RECEIVED_AT,
        received_timestamp_provenance=TimestampProvenance.PLATFORM_RECEIVED,
        source_event_key="synthetic-source-event",
        idempotency_key="synthetic-idempotency",
        **kwargs,
    )


def test_advisory_evidence_is_strictly_advisory_and_input_guards_validate() -> None:
    analysis = _analysis(BASE_SOURCE)
    zero_payload = build_extractor_input(
        BASE_SOURCE,
        replace(analysis, candidates=(), cues=()),
        sender_family="synth#",
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    )
    assert zero_payload["advisory_evidence"] == []

    wrong_candidate = replace(
        analysis.candidates[0],
        value={"minor_units": 1, "currency": "USD", "currency_provenance": "explicit_code"},
    )
    conflicting = build_extractor_input(
        BASE_SOURCE,
        replace(analysis, candidates=(wrong_candidate,)),
        sender_family="synth#",
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    )
    assert len(conflicting["advisory_evidence"]) >= 1

    result = parse_and_normalize_extraction(
        _posted(BASE_SOURCE),
        BASE_SOURCE,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    )
    assert result.transaction is not None
    assert result.transaction.minor_units == 125_000
    assert result.transaction.currency == "INR"
    assert result.transaction.account_reference == "1234"

    with pytest.raises(ValueError, match="nonempty"):
        build_extractor_input("", analysis, sender_family="synth", primary_currency="INR", enabled_profile_ids=("core-en",))
    with pytest.raises(ValueError, match="does not match"):
        build_extractor_input("Different SMS", analysis, sender_family="synth", primary_currency="INR", enabled_profile_ids=("core-en",))
    with pytest.raises(ValueError, match="sender family"):
        build_extractor_input(BASE_SOURCE, analysis, sender_family="  ", primary_currency="INR", enabled_profile_ids=("core-en",))


@pytest.mark.parametrize(
    ("missing", "reason"),
    [
        ("amount", "extractor_missing_amount"),
        ("direction", "extractor_missing_direction"),
        ("account", "extractor_missing_account"),
    ],
)
def test_posted_mandatory_fields_are_required(missing: str, reason: str) -> None:
    payload = json.loads(_posted(BASE_SOURCE))
    del payload[missing]
    with pytest.raises(ExtractionValidationError, match=reason):
        parse_and_normalize_extraction(
            json.dumps(payload),
            BASE_SOURCE,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
        )
    outcome = _process(_coordinator(lambda _request, _token: json.dumps(payload)), BASE_SOURCE)
    assert outcome.status == "review"
    assert outcome.reason_codes == (reason,)


def test_evidence_span_mismatch_and_out_of_bounds_fail_closed() -> None:
    mismatch = json.loads(_posted(BASE_SOURCE))
    mismatch["amount"]["evidence"]["text"] = "INR 9,999"
    for strict in (False, True):
        with pytest.raises(ExtractionValidationError, match="extractor_evidence_mismatch"):
            parse_and_normalize_extraction(
                json.dumps(mismatch),
                BASE_SOURCE,
                primary_currency="INR",
                enabled_profile_ids=("core-en", "india"),
                strict_span_coordinates=strict,
            )
    outcome = _process(_coordinator(lambda _request, _token: json.dumps(mismatch)), BASE_SOURCE)
    assert outcome.status == "review"
    assert outcome.reason_codes == ("extractor_evidence_mismatch",)

    out_of_bounds = json.loads(_posted(BASE_SOURCE))
    out_of_bounds["account"]["evidence"]["end_scalar"] = len(BASE_SOURCE) + 1
    with pytest.raises(ExtractionValidationError, match="extractor_evidence_out_of_bounds"):
        parse_and_normalize_extraction(
            json.dumps(out_of_bounds),
            BASE_SOURCE,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
            strict_span_coordinates=True,
        )
    strict_outcome = _process(
        _coordinator(
            lambda _request, _token: json.dumps(out_of_bounds),
            strict_span_coordinates=True,
        ),
        BASE_SOURCE,
    )
    assert strict_outcome.status == "review"
    assert strict_outcome.reason_codes == ("extractor_evidence_out_of_bounds",)


def test_relaxed_span_coordinates_resolves_off_by_one_out_of_bounds_negative_and_emoji() -> None:
    # Off-by-one coordinates recover exact offsets when verbatim text exists uniquely.
    shifted = _posted_dict(BASE_SOURCE)
    shifted["amount"]["evidence"] = {"start_scalar": 1, "end_scalar": 13, "text": "INR 1,250.00"}
    shifted["direction"]["evidence"] = {"start_scalar": 16, "end_scalar": 23, "text": "debited"}
    shifted["account"]["evidence"] = {"start_scalar": 39, "end_scalar": 45, "text": "XX1234"}
    result = parse_and_normalize_extraction(
        json.dumps(shifted),
        BASE_SOURCE,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    )
    assert result.transaction is not None
    assert result.transaction.amount_span == SourceSpan(0, 12, "INR 1,250.00")
    assert result.transaction.direction_span == SourceSpan(17, 24, "debited")
    assert result.transaction.account_span == SourceSpan(38, 44, "XX1234")
    with pytest.raises(ExtractionValidationError, match="extractor_evidence_mismatch"):
        parse_and_normalize_extraction(
            json.dumps(shifted),
            BASE_SOURCE,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
            strict_span_coordinates=True,
        )

    # Out-of-bounds and negative integer coordinate hints recover verbatim evidence in relaxed mode.
    oob_and_neg = _posted_dict(BASE_SOURCE)
    oob_and_neg["amount"]["evidence"] = {"start_scalar": 999, "end_scalar": 1011, "text": "INR 1,250.00"}
    oob_and_neg["direction"]["evidence"] = {"start_scalar": 24, "end_scalar": 17, "text": "debited"}
    oob_and_neg["account"]["evidence"] = {"start_scalar": -5, "end_scalar": -1, "text": "XX1234"}
    relaxed_oob = parse_and_normalize_extraction(
        json.dumps(oob_and_neg),
        BASE_SOURCE,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    )
    assert relaxed_oob.transaction is not None
    assert relaxed_oob.transaction.amount_span == SourceSpan(0, 12, "INR 1,250.00")
    assert relaxed_oob.transaction.direction_span == SourceSpan(17, 24, "debited")
    assert relaxed_oob.transaction.account_span == SourceSpan(38, 44, "XX1234")
    with pytest.raises(ExtractionValidationError, match="extractor_evidence_out_of_bounds"):
        parse_and_normalize_extraction(
            json.dumps(oob_and_neg),
            BASE_SOURCE,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
            strict_span_coordinates=True,
        )

    # Non-BMP emoji scalar offsets recover true zero-based Unicode scalar spans.
    emoji_source = "Alert 💳🎉: INR 1,250.00 was debited from account XX1234 at Café ☕."
    emoji_payload = _posted_dict(
        emoji_source,
        counterparty={
            "value": "Café",
            "evidence": {"start_scalar": 65, "end_scalar": 69, "text": "Café"},
        },
    )
    # Simulate UTF-16-shifted indices where non-BMP emoji bumped offsets by +2.
    emoji_payload["amount"]["evidence"]["start_scalar"] += 2
    emoji_payload["amount"]["evidence"]["end_scalar"] += 2
    emoji_payload["account"]["evidence"]["start_scalar"] += 2
    emoji_payload["account"]["evidence"]["end_scalar"] += 2
    emoji_res = parse_and_normalize_extraction(
        json.dumps(emoji_payload, ensure_ascii=False),
        emoji_source,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    )
    assert emoji_res.transaction is not None
    for span in (
        emoji_res.transaction.amount_span,
        emoji_res.transaction.direction_span,
        emoji_res.transaction.account_span,
        emoji_res.transaction.counterparty_span,
    ):
        assert span is not None
        assert emoji_source[span.start_scalar : span.end_scalar] == span.text
        assert SourceSpan.from_source(emoji_source, span.start_scalar, span.end_scalar) == span


def test_relaxed_span_coordinates_multi_occurrence_nearest_tie_break_and_overlap() -> None:
    multi_source = "Ref XX1234: INR 50.00 debited from account XX1234; note XX1234."
    assert [
        idx
        for idx in range(len(multi_source))
        if multi_source.startswith("XX1234", idx)
    ] == [4, 43, 56]

    # Fast path honors exact coordinates even when multiple occurrences exist.
    assert SourceSpan.from_payload(
        {"start_scalar": 56, "end_scalar": 62, "text": "XX1234"}, multi_source
    ) == SourceSpan(56, 62, "XX1234")

    # Non-negative start_scalar picks nearest occurrence.
    assert SourceSpan.from_payload(
        {"start_scalar": 40, "end_scalar": 41, "text": "XX1234"}, multi_source
    ) == SourceSpan(43, 49, "XX1234")
    assert SourceSpan.from_payload(
        {"start_scalar": 99, "end_scalar": 105, "text": "XX1234"}, multi_source
    ) == SourceSpan(56, 62, "XX1234")

    # Negative start_scalar picks first occurrence.
    assert SourceSpan.from_payload(
        {"start_scalar": -1, "end_scalar": -1, "text": "XX1234"}, multi_source
    ) == SourceSpan(4, 10, "XX1234")

    # Equal distance ties break to smaller start offset.
    tie_source = "XX1234....XX1234"
    assert SourceSpan.from_payload(
        {"start_scalar": 5, "end_scalar": 11, "text": "XX1234"}, tie_source
    ) == SourceSpan(0, 6, "XX1234")

    # Overlapping matches are all discovered (advance by found + 1).
    overlap_source = "1111"
    assert SourceSpan.from_payload(
        {"start_scalar": 1, "end_scalar": 2, "text": "111"}, overlap_source
    ) == SourceSpan(1, 4, "111")


def test_relaxed_span_coordinates_rejects_hallucinations_empty_bad_types_and_surrogates() -> None:
    # Case-insensitive matching resolves in relaxed mode (returning verbatim source slice)
    # while remaining rejected in strict mode.
    assert SourceSpan.from_payload(
        {"start_scalar": 0, "end_scalar": 12, "text": "inr 1,250.00"}, BASE_SOURCE
    ) == SourceSpan(0, 12, "INR 1,250.00")
    with pytest.raises(ExtractionValidationError, match="extractor_evidence_mismatch"):
        SourceSpan.from_payload(
            {"start_scalar": 0, "end_scalar": 12, "text": "inr 1,250.00"},
            BASE_SOURCE,
            strict_coordinates=True,
        )

    # Hallucinated, empty, whitespace-only, non-string, or surrogate text raises extractor_evidence_mismatch.
    for bad_text in ("INR 9,999.00", "", "   \n\t ", 123, "\ud800"):
        with pytest.raises(ExtractionValidationError, match="extractor_evidence_mismatch"):
            SourceSpan.from_payload(
                {"start_scalar": 0, "end_scalar": 12, "text": bad_text}, BASE_SOURCE
            )

    # Empty text inside full extraction payload fails closed.
    empty_payload = _posted_dict(BASE_SOURCE)
    empty_payload["amount"]["evidence"] = {"start_scalar": 0, "end_scalar": 0, "text": ""}
    with pytest.raises(ExtractionValidationError, match="extractor_evidence_mismatch"):
        parse_and_normalize_extraction(
            json.dumps(empty_payload),
            BASE_SOURCE,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
        )

    # Non-integer or boolean offsets fail with extractor_evidence_out_of_bounds.
    for bad_start, bad_end in ((True, 12), (0, False), (0.0, 12), ("0", 12), (0, None)):
        with pytest.raises(ExtractionValidationError, match="extractor_evidence_out_of_bounds"):
            SourceSpan.from_payload(
                {"start_scalar": bad_start, "end_scalar": bad_end, "text": "INR 1,250.00"},
                BASE_SOURCE,
            )

    # Surrogate code points in source fail with extractor_evidence_out_of_bounds.
    with pytest.raises(ExtractionValidationError, match="extractor_evidence_out_of_bounds"):
        SourceSpan.from_payload(
            {"start_scalar": 0, "end_scalar": 3, "text": "INR"},
            "INR 10 \ud800",
        )

    # Wrong evidence keys fail with extractor_evidence_invalid.
    with pytest.raises(ExtractionValidationError, match="extractor_evidence_invalid"):
        SourceSpan.from_payload({"start_scalar": 0, "end_scalar": 3}, BASE_SOURCE)


def test_relaxed_collect_grounded_extractor_fields_and_coordinator_strict_vs_relaxed() -> None:
    source = "INR 1,250.00 was debited from account XX1234 at SYNTH CAFE."
    partial_wrong_coords = {
        "decision": "posted",
        "amount": {
            "value": "1250.00",
            "currency": "INR",
            "evidence": {"start_scalar": 200, "end_scalar": 212, "text": "INR 1,250.00"},
        },
        "direction": {
            "value": "debit",
            "evidence": {"start_scalar": -1, "end_scalar": -1, "text": "account"},
        },
        "account": {
            "reference": "XX9999",
            "evidence": {"start_scalar": 1, "end_scalar": 7, "text": "XX1234"},
        },
        "counterparty": {
            "value": "SYNTH CAFE",
            "evidence": {"start_scalar": 100, "end_scalar": 110, "text": "SYNTH CAFE"},
        },
    }
    relaxed_fields = collect_grounded_extractor_fields(
        json.dumps(partial_wrong_coords),
        source,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    )
    by_field = {item.field: item for item in relaxed_fields}
    assert set(by_field) == {"amount", "direction", "account", "counterparty"}
    assert by_field["amount"].validation_state == "valid"
    assert by_field["amount"].source_span == SourceSpan(0, 12, "INR 1,250.00")
    assert by_field["direction"].validation_state == "grounded_only"
    assert by_field["direction"].source_span == SourceSpan(30, 37, "account")
    assert by_field["account"].validation_state == "grounded_only"
    assert by_field["account"].source_span == SourceSpan(38, 44, "XX1234")
    assert by_field["counterparty"].validation_state == "valid"
    assert by_field["counterparty"].source_span == SourceSpan(48, 58, "SYNTH CAFE")

    assert (
        collect_grounded_extractor_fields(
            json.dumps(partial_wrong_coords),
            source,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
            strict_span_coordinates=True,
        )
        == ()
    )

    # Coordinator: relaxed mode succeeds with snapped spans; strict mode routes to review.
    wrong_coord_posted = _posted_dict(source)
    wrong_coord_posted["amount"]["evidence"]["start_scalar"] = 500
    wrong_coord_posted["amount"]["evidence"]["end_scalar"] = 512
    wrong_coord_posted["direction"]["evidence"]["start_scalar"] = -2
    wrong_coord_posted["direction"]["evidence"]["end_scalar"] = -1
    wrong_coord_posted["account"]["evidence"]["start_scalar"] = 0
    wrong_coord_posted["account"]["evidence"]["end_scalar"] = 6
    catalog = (AccountCatalogEntry("acct-1", "bank_account", ("XX1234",)),)

    relaxed_outcome = _process(
        _coordinator(lambda *_args: json.dumps(wrong_coord_posted), catalog=catalog),
        source,
    )
    assert relaxed_outcome.status == "eligible"
    assert relaxed_outcome.result is not None and relaxed_outcome.result.transaction is not None
    assert relaxed_outcome.result.transaction.amount_span == SourceSpan(0, 12, "INR 1,250.00")
    assert relaxed_outcome.result.transaction.direction_span == SourceSpan(17, 24, "debited")
    assert relaxed_outcome.result.transaction.account_span == SourceSpan(38, 44, "XX1234")

    strict_outcome = _process(
        _coordinator(
            lambda *_args: json.dumps(wrong_coord_posted),
            catalog=catalog,
            strict_span_coordinates=True,
        ),
        source,
    )
    assert strict_outcome.status == "review"
    assert strict_outcome.reason_codes == ("extractor_evidence_out_of_bounds",)
    assert strict_outcome.review_case is not None
    assert [
        item for item in strict_outcome.review_case.field_evidence if item.origin == "slm"
    ] == []

    # Relaxed coordinator preserves salvaged SLM spans on review when semantic validation fails.
    relaxed_review = _process(
        _coordinator(lambda *_args: json.dumps(partial_wrong_coords), catalog=catalog),
        source,
    )
    assert relaxed_review.status == "review"
    assert relaxed_review.review_case is not None
    salvaged = {
        item.field: item
        for item in relaxed_review.review_case.field_evidence
        if item.origin == "slm"
    }
    assert salvaged["amount"].source_span == SourceSpan(0, 12, "INR 1,250.00")
    assert salvaged["counterparty"].source_span == SourceSpan(48, 58, "SYNTH CAFE")


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ('{"decision":"none","decision":"abstain"}', "extractor_duplicate_json_key"),
        (
            '{"decision":"posted","amount":{"value":"1","value":"2"}}',
            "extractor_duplicate_json_key",
        ),
        (
            '{"decision":"posted","amount":{"value":"1","currency":"INR","evidence":{"start_scalar":0,"start_scalar":1}}}',
            "extractor_duplicate_json_key",
        ),
        ('{"decision":"none"} trailing', "extractor_extra_content"),
        ('```json\n{"decision":"none"}\n```', "extractor_malformed_json"),
        ('[{"decision":"none"}]', "extractor_output_not_object"),
        ('{"decision":NaN}', "extractor_malformed_json"),
        ('{"decision":123}', "extractor_decision_type_invalid"),
        ('{"decision":"maybe"}', "extractor_unknown_decision"),
        ('{"decision":"none","amount":null}', "extractor_non_posted_extra_fields"),
        (" " * (RAW_OUTPUT_UTF8_BYTE_LIMIT + 1), "runtime_output_truncated"),
        ("\ud800", "extractor_malformed_json"),
    ],
)
def test_strict_json_decoding_limits_and_decision_guards_fail_closed(
    raw: str, reason: str
) -> None:
    with pytest.raises(ExtractionValidationError, match=reason):
        parse_and_normalize_extraction(
            raw,
            "Synthetic source",
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
        )


def test_exact_utf8_byte_limit_passes() -> None:
    core = '{"decision":"none"}'
    padded = core + (" " * (RAW_OUTPUT_UTF8_BYTE_LIMIT - len(core)))
    assert len(padded.encode("utf-8")) == RAW_OUTPUT_UTF8_BYTE_LIMIT
    assert parse_and_normalize_extraction(
        padded,
        "Synthetic source",
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    ) == ExtractionResult("none")


@pytest.mark.parametrize(
    "source",
    [
        "😀 INR 1,250.00 was debited from account XX1234.",
        "e\u0301 INR 1,250.00 was debited from account XX1234.",
        "Ａ INR 1,250.00 was debited from account XX1234.",
    ],
)
def test_unicode_scalar_spans_cover_emoji_combining_marks_and_fullwidth_text(source: str) -> None:
    result = parse_and_normalize_extraction(
        _posted(source),
        source,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    )
    assert result.transaction is not None
    span = result.transaction.amount_span
    assert source[span.start_scalar : span.end_scalar] == span.text
    assert SourceSpan.from_source(source, span.start_scalar, span.end_scalar) == span


def test_escaped_json_preserves_unicode_scalar_span_and_counterparty_normalization() -> None:
    source = "INR 10.00 was credited to account XX1234 from CAF\u00c9   MART."
    payload = _posted_dict(
        source,
        amount_text="INR 10.00",
        amount_value="10.00",
        direction_text="credited",
        direction_value="credit",
        account_text="XX1234",
        counterparty={
            "value": "CAF\u00c9   MART",
            "evidence": _span(source, "CAF\u00c9   MART"),
        },
    )
    result = parse_and_normalize_extraction(
        json.dumps(payload, ensure_ascii=True),
        source,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    )
    assert result.transaction is not None
    assert result.transaction.counterparty == "caf\u00e9 mart"
    assert normalize_counterparty("  ") == ""
    assert normalize_counterparty("a" * 257) == ""


@pytest.mark.parametrize(
    ("amount_text", "declared", "reason"),
    [
        ("INR 1.234", "1.234", "extractor_amount_invalid"),
        ("INR 92233720368547758.08", "92233720368547758.08", "extractor_amount_invalid"),
        ("INR 1,250.00", "1251.00", "extractor_amount_value_disagreement"),
        ("INR 1,250.00", "01250.00", "extractor_amount_invalid"),
    ],
)
def test_money_precision_overflow_and_value_disagreement(
    amount_text: str, declared: str, reason: str
) -> None:
    source = f"{amount_text} was debited from account XX1234."
    payload = _posted_dict(source, amount_text=amount_text, amount_value=declared)
    with pytest.raises(ExtractionValidationError, match=reason):
        parse_and_normalize_extraction(
            json.dumps(payload),
            source,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
        )


def test_currency_direction_and_account_grounding_guards() -> None:
    # Mismatched currency marker vs declared currency fails closed.
    src_usd = "USD 10.00 was debited from account XX1234."
    bad_currency = _posted_dict(src_usd, amount_text="USD 10.00", amount_value="10.00", currency="INR")
    with pytest.raises(ExtractionValidationError, match="extractor_currency_invalid"):
        parse_and_normalize_extraction(
            json.dumps(bad_currency),
            src_usd,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
        )

    # Bare amount grounds only to primary_currency, not arbitrary foreign currency.
    src_bare = "Amount 10.00 debited from account XX1234."
    bare_ok = _posted_dict(src_bare, amount_text="10.00", amount_value="10.00", currency="INR")
    assert parse_and_normalize_extraction(
        json.dumps(bare_ok),
        src_bare,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    ).decision == "posted"
    bare_bad = _posted_dict(src_bare, amount_text="10.00", amount_value="10.00", currency="USD")
    with pytest.raises(ExtractionValidationError, match="extractor_currency_invalid"):
        parse_and_normalize_extraction(
            json.dumps(bare_bad),
            src_bare,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
        )

    # Ungrounded direction cue fails closed.
    bad_dir = _posted_dict(BASE_SOURCE, direction_text="account", direction_value="debit")
    with pytest.raises(ExtractionValidationError, match="extractor_direction_invalid"):
        parse_and_normalize_extraction(
            json.dumps(bad_dir),
            BASE_SOURCE,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
        )

    # Account reference normalization handles VPAs and single 3..8 digit masked suffixes.
    assert normalize_account_reference("User.Name@SynthBank") == "user.name@synthbank"
    assert normalize_account_reference("Card ••••7788") == "7788"
    assert normalize_account_reference("12") == ""
    assert normalize_account_reference("123456789012") == ""
    assert normalize_account_reference("XX1234 and XX5678") == ""

    bad_acct = _posted_dict(BASE_SOURCE, account_text="XX1234", account_ref="XX9999")
    with pytest.raises(ExtractionValidationError, match="extractor_account_reference_invalid"):
        parse_and_normalize_extraction(
            json.dumps(bad_acct),
            BASE_SOURCE,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
        )


def test_collect_grounded_extractor_fields_salvages_valid_and_grounded_only_fields() -> None:
    # Amount is valid, direction is grounded_only (wrong verb), account is grounded_only (wrong ref).
    partial = _posted_dict(
        BASE_SOURCE,
        direction_text="account",
        direction_value="debit",
        account_text="XX1234",
        account_ref="XX9999",
    )
    fields = collect_grounded_extractor_fields(
        json.dumps(partial),
        BASE_SOURCE,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    )
    by_field = {item.field: item for item in fields}
    assert by_field["amount"].validation_state == "valid"
    assert by_field["amount"].normalized_value == {"minor_units": 125_000, "currency": "INR"}
    assert by_field["direction"].validation_state == "grounded_only"
    assert by_field["direction"].normalized_value is None
    assert by_field["account"].validation_state == "grounded_only"
    assert by_field["account"].normalized_value is None

    # Coordinator preserves salvaged fields on ReviewCase without promoting invalid output.
    outcome = _process(_coordinator(lambda *_args: json.dumps(partial)), BASE_SOURCE)
    assert outcome.status == "review"
    assert outcome.result is None
    assert outcome.review_case is not None
    slm_evidence = [item for item in outcome.review_case.field_evidence if item.origin == "slm"]
    assert {item.field for item in slm_evidence} == {"amount", "direction", "account"}

    # Malformed JSON or non-posted output yields no salvaged fields.
    assert collect_grounded_extractor_fields(
        "{not json", BASE_SOURCE, primary_currency="INR", enabled_profile_ids=("core-en",)
    ) == ()
    assert collect_grounded_extractor_fields(
        '{"decision":"none"}', BASE_SOURCE, primary_currency="INR", enabled_profile_ids=("core-en",)
    ) == ()

    # ExtractorFieldEvidence enforces provenance invariants.
    span = SourceSpan.from_source(BASE_SOURCE, 0, 3)
    with pytest.raises(ValueError, match="analyzer suggestion"):
        ExtractorFieldEvidence("amount", span, None, "suggestion", "extractor_validation", origin="slm")
    with pytest.raises(ValueError, match="labeled suggestion"):
        ExtractorFieldEvidence(
            "amount", span, None, "valid", "analysis_advisory", origin="advisory_analyzer"
        )


def test_project_apple_fm_flat_output_handles_posted_non_posted_and_rejects_malformed() -> None:
    base_flat: dict[str, object] = {
        key: ("" if key in APPLE_STRING_FIELDS else 0) for key in APPLE_FLAT_FIELDS
    }
    assert project_apple_fm_flat_output({**base_flat, "decision": "none"}) == {"decision": "none"}
    assert project_apple_fm_flat_output({**base_flat, "decision": "abstain"}) == {
        "decision": "abstain"
    }

    posted_flat = {
        **base_flat,
        "decision": "posted",
        "amountValue": "1250.00",
        "amountCurrency": "INR",
        "amountStart": 0,
        "amountEnd": 12,
        "amountText": "INR 1,250.00",
        "directionValue": "debit",
        "directionStart": 17,
        "directionEnd": 24,
        "directionText": "debited",
        "accountReference": "XX1234",
        "accountStart": 38,
        "accountEnd": 44,
        "accountText": "XX1234",
    }
    projected = project_apple_fm_flat_output(posted_flat)
    assert projected["counterparty"] is None
    assert parse_and_normalize_extraction(
        json.dumps(projected),
        BASE_SOURCE,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    ).decision == "posted"

    with pytest.raises(ValueError, match="non-posted"):
        project_apple_fm_flat_output({**base_flat, "decision": "none", "amountValue": "5.00"})
    with pytest.raises(ValueError, match="offset type"):
        project_apple_fm_flat_output({**posted_flat, "amountStart": True})
    with pytest.raises(ValueError, match="fields are invalid"):
        project_apple_fm_flat_output({"decision": "none"})


def test_account_resolution_ownership_and_five_minute_duplicate_boundaries() -> None:
    assert resolve_account(None, ()).status == ResolutionStatus.MISSING
    assert resolve_account("XX1234", ()).status == ResolutionStatus.UNRESOLVED

    unowned = AccountCatalogEntry("acct-other", "bank_account", ("XX1234",), owned=False)
    owned = AccountCatalogEntry("acct-1", "bank_account", ("A/c **1234",))
    unique = resolve_account("XX1234", (unowned, owned))
    assert unique.status == ResolutionStatus.UNIQUELY_RESOLVED
    assert unique.account_id == "acct-1"

    vpa_entry = AccountCatalogEntry("acct-vpa", "vpa", ("SynthUser@SynthBank",))
    vpa_resolved = resolve_account("synthuser@synthbank", (vpa_entry,))
    assert vpa_resolved.status == ResolutionStatus.UNIQUELY_RESOLVED
    assert vpa_resolved.account_id == "acct-vpa"

    ambiguous = resolve_account(
        "XX1234",
        (owned, AccountCatalogEntry("acct-2", "card", ("XX1234",))),
    )
    assert ambiguous.status == ResolutionStatus.AMBIGUOUS
    assert ambiguous.account_id is None

    prior = RecentTransactionRecord(
        account_id="acct-1",
        direction="debit",
        minor_units=125_000,
        currency="INR",
        received_at_epoch_ms=1_000_000,
        source_id="src-1",
        operation_id="op-1",
    )
    # Exact 300,000 ms boundary matches; 300,001 ms does not.
    assert is_within_duplicate_window(
        minor_units=125_000,
        currency="INR",
        direction="debit",
        account_id="acct-1",
        received_at_epoch_ms=1_000_000 + DUPLICATE_WINDOW_MS,
        recent_transactions=(prior,),
    )
    assert not is_within_duplicate_window(
        minor_units=125_000,
        currency="INR",
        direction="debit",
        account_id="acct-1",
        received_at_epoch_ms=1_000_000 + DUPLICATE_WINDOW_MS + 1,
        recent_transactions=(prior,),
    )
    # Opposite direction, different account, self source/operation, or None account never collide.
    assert not is_within_duplicate_window(
        minor_units=125_000,
        currency="INR",
        direction="credit",
        account_id="acct-1",
        received_at_epoch_ms=1_000_000,
        recent_transactions=(prior,),
    )
    assert not is_within_duplicate_window(
        minor_units=125_000,
        currency="INR",
        direction="debit",
        account_id="acct-2",
        received_at_epoch_ms=1_000_000,
        recent_transactions=(prior,),
    )
    assert not is_within_duplicate_window(
        minor_units=125_000,
        currency="INR",
        direction="debit",
        account_id="acct-1",
        received_at_epoch_ms=1_000_000,
        recent_transactions=(prior,),
        current_source_id="src-1",
    )
    assert not is_within_duplicate_window(
        minor_units=125_000,
        currency="INR",
        direction="debit",
        account_id="acct-1",
        received_at_epoch_ms=1_000_000,
        recent_transactions=(prior,),
        current_operation_id="op-1",
    )
    assert not is_within_duplicate_window(
        minor_units=125_000,
        currency="INR",
        direction="debit",
        account_id=None,
        received_at_epoch_ms=1_000_000,
        recent_transactions=(prior,),
    )

    fp = hashlib.sha256(b"synthetic").hexdigest()
    assert assess_duplicate(
        idempotency_key="k1",
        source_event_key="s1",
        transaction_fingerprint_value=fp,
        known_transaction_fingerprints=frozenset({fp}),
    ).status == DuplicateStatus.POSSIBLE_DUPLICATE
    assert assess_duplicate(
        idempotency_key="k1",
        source_event_key="s2",
        transaction_fingerprint_value=fp,
        persisted_idempotency_keys=frozenset({"k1"}),
    ).status == DuplicateStatus.ALREADY_PERSISTED
    assert assess_duplicate(
        idempotency_key="k2",
        source_event_key="s1",
        transaction_fingerprint_value=fp,
        persisted_source_event_keys=frozenset({"s1"}),
    ).status == DuplicateStatus.ALREADY_PERSISTED


def test_evaluate_persistence_enforces_all_integrity_semantic_and_mode_gates() -> None:
    parsed = parse_and_normalize_extraction(
        _posted(BASE_SOURCE),
        BASE_SOURCE,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    )
    resolution = resolve_account("XX1234", (AccountCatalogEntry("acct-1", "bank_account", ("XX1234",)),))
    fp = transaction_fingerprint(
        minor_units=125_000,
        currency="INR",
        direction="debit",
        account_id="acct-1",
        received_at_epoch_ms=RECEIVED_AT,
    )
    clear_dup = assess_duplicate(
        idempotency_key="k1", source_event_key="s1", transaction_fingerprint_value=fp
    )
    base_ctx = PersistenceContext(
        received_at_epoch_ms=RECEIVED_AT,
        received_timestamp_provenance=TimestampProvenance.PLATFORM_RECEIVED,
        account_resolution=resolution,
        duplicate_assessment=clear_dup,
        rollout_mode="automatic",
        extractor_mode_valid=True,
        claim_ownership_current=True,
        configuration_hash_matches=True,
        operation_integrity_valid=True,
    )
    ok = evaluate_persistence(parsed, base_ctx)
    assert ok.result == GateResult.ELIGIBLE and ok.safe_to_persist

    blocked = evaluate_persistence(parsed, replace(base_ctx, rollout_mode="shadow"))
    assert blocked.result == GateResult.BLOCKED_BY_MODE
    assert blocked.primary_reason == "persistence_blocked_by_rollout_mode"

    bad_integrity = evaluate_persistence(parsed, replace(base_ctx, operation_integrity_valid=False))
    assert bad_integrity.result == GateResult.INVALID_OPERATION
    assert bad_integrity.primary_reason == "persistence_operation_integrity_invalid"

    bad_hash = evaluate_persistence(parsed, replace(base_ctx, configuration_hash_matches=False))
    assert bad_hash.result == GateResult.INVALID_OPERATION
    assert bad_hash.primary_reason == "persistence_configuration_hash_mismatch"

    bad_claim = evaluate_persistence(parsed, replace(base_ctx, claim_ownership_current=False))
    assert bad_claim.result == GateResult.INVALID_OPERATION
    assert bad_claim.primary_reason == "persistence_claim_ownership_invalid"

    bad_mode = evaluate_persistence(parsed, replace(base_ctx, extractor_mode_valid=False))
    assert bad_mode.result == GateResult.REVIEW_REQUIRED
    assert bad_mode.primary_reason == "persistence_extractor_mode_invalid"

    not_posted = evaluate_persistence(ExtractionResult("none"), base_ctx)
    assert not_posted.result == GateResult.NOT_POSTED


def test_coordinator_tombstones_prefilter_outgoing_invalid_and_abstain() -> None:
    calls: list[dict] = []

    def model(payload, _token):
        calls.append(payload)
        return '{"decision":"none"}'

    # Prefilter excludes OTP with body purged and zero model calls.
    excluded = _process(_coordinator(model), "Your synthetic OTP is 123456.")
    assert excluded.status == "tombstoned_excluded"
    assert excluded.model_invoked is False
    assert excluded.body_retained is False
    assert excluded.review_case is None
    assert calls == []

    # Bypassing prefilter invokes the model and settles valid none as tombstoned_none.
    bypass = _process(_coordinator(model, apply_prefilter=False), "Your synthetic OTP is 123456.")
    assert bypass.status == "tombstoned_none"
    assert bypass.model_invoked is True
    assert bypass.body_retained is False
    assert len(calls) == 1

    # Invalid and outgoing inputs bypass model with tombstoned_excluded.
    outgoing = _process(_coordinator(model), "Synthetic outgoing message.", is_outgoing=True)
    invalid = _process(_coordinator(model), "", input_valid=False)
    assert outgoing.status == invalid.status == "tombstoned_excluded"
    assert outgoing.reason_codes == ("reliable_outgoing_metadata",)
    assert invalid.reason_codes == ("invalid_input",)

    # Abstain retains review.
    abstain = _process(
        _coordinator(lambda *_args: '{"decision":"abstain"}'),
        "INR 500.00 balance available in account XX1234.",
    )
    assert abstain.status == "review"
    assert abstain.review_case is not None
    assert abstain.reason_codes == ("extractor_abstained",)


def test_coordinator_receipt_timestamp_provenance_and_time_field_rejection() -> None:
    payload = json.loads(_posted(BASE_SOURCE))
    payload["transaction_time"] = "2026-01-01"
    with pytest.raises(ExtractionValidationError, match="extractor_posted_field_set_invalid"):
        parse_and_normalize_extraction(
            json.dumps(payload),
            BASE_SOURCE,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
        )

    catalog = (AccountCatalogEntry("acct-1", "bank_account", ("XX1234",)),)
    coord = _coordinator(lambda *_args: _posted(BASE_SOURCE), catalog=catalog)
    platform = _process(coord, BASE_SOURCE)
    assert platform.status == "eligible"
    assert platform.received_at_epoch_ms == RECEIVED_AT
    assert platform.received_timestamp_provenance == TimestampProvenance.PLATFORM_RECEIVED

    historical = coord.process(
        source=BASE_SOURCE,
        raw_sender="AD-SYNTH1",
        operation_id="11111111-1111-4111-8111-111111111111",
        operation_config_hash=CONFIG_HASH,
        received_at_epoch_ms=RECEIVED_AT,
        received_timestamp_provenance=TimestampProvenance.ACQUISITION_SUPPLIED_MESSAGE_TIME,
        source_event_key="synthetic-source-event-hist",
        idempotency_key="synthetic-idempotency-hist",
    )
    assert historical.status == "eligible"

    invalid_prov = coord.process(
        source=BASE_SOURCE,
        raw_sender="AD-SYNTH1",
        operation_id="11111111-1111-4111-8111-111111111111",
        operation_config_hash=CONFIG_HASH,
        received_at_epoch_ms=RECEIVED_AT,
        received_timestamp_provenance=TimestampProvenance.ADMISSION_TIME,
        source_event_key="synthetic-source-event",
        idempotency_key="synthetic-idempotency",
    )
    assert invalid_prov.status == "review"
    assert "persistence_receipt_timestamp_provenance_invalid" in invalid_prov.reason_codes
    assert invalid_prov.review_case is not None
    assert invalid_prov.review_case.to_dict()["receipt_timestamp"]["provenance"] == "admission_time"


def test_coordinator_runtime_failures_cancellation_and_no_wall_clock_deadline() -> None:
    observed: dict[str, object] = {}

    def slow_runtime(payload, token):
        observed["has_deadline"] = "deadline" in payload
        observed["cancelled"] = token.cancelled
        return _posted(BASE_SOURCE)

    catalog = (AccountCatalogEntry("acct-1", "bank_account", ("XX1234",)),)
    assert _process(_coordinator(slow_runtime, catalog=catalog), BASE_SOURCE).status == "eligible"
    assert observed == {"has_deadline": False, "cancelled": False}

    # Pre-cancelled skips model.
    pre_token = CancellationToken()
    pre_token.cancel()
    calls: list[bool] = []
    pre = _process(
        _coordinator(lambda *_args: calls.append(True) or '{"decision":"none"}'),
        BASE_SOURCE,
        cancellation=pre_token,
    )
    assert pre.status == "interrupted" and pre.model_invoked is False
    assert pre.reason_codes == ("user_cancelled",) and calls == []

    # Post-invoke cancellation fences late output.
    late_token = CancellationToken()

    def late_runtime(_payload, token):
        token.cancel()
        return _posted(BASE_SOURCE)

    late = _process(_coordinator(late_runtime), BASE_SOURCE, cancellation=late_token)
    assert late.status == "interrupted" and late.result is None
    assert late.reason_codes == ("user_cancelled",) and late.review_case is not None

    # Truncation, unavailable, runtime failure, and KeyboardInterrupt route safely.
    for exc, expected_status, expected_reason in (
        (RuntimeTruncatedError(), "review", "runtime_output_truncated"),
        (RuntimeUnavailableError(), "review", "runtime_unavailable"),
        (RuntimeError("synthetic"), "review", "runtime_failure"),
        (KeyboardInterrupt(), "interrupted", "process_interrupted"),
    ):
        def failing(_payload, _token, error=exc):
            raise error

        outcome = _process(_coordinator(failing), "INR 100.00 notice for account XX1234.")
        assert outcome.status == expected_status
        assert outcome.result is None
        assert outcome.reason_codes == (expected_reason,)
        assert outcome.review_case is not None


def test_coordinator_account_and_duplicate_blocks_eligibility() -> None:
    ambiguous_catalog = (
        AccountCatalogEntry("acct-1", "bank_account", ("**1234",)),
        AccountCatalogEntry("acct-2", "card", ("XX1234",)),
    )
    ambiguous = _process(
        _coordinator(lambda *_args: _posted(BASE_SOURCE), catalog=ambiguous_catalog), BASE_SOURCE
    )
    assert ambiguous.status == "review"
    assert "account_resolution_ambiguous" in ambiguous.reason_codes

    unresolved = _process(_coordinator(lambda *_args: _posted(BASE_SOURCE)), BASE_SOURCE)
    assert unresolved.status == "review"
    assert unresolved.account_resolution is not None
    assert unresolved.account_resolution.status == ResolutionStatus.UNRESOLVED
    assert "account_resolution_unresolved" in unresolved.reason_codes

    persisted = _process(
        _coordinator(
            lambda *_args: _posted(BASE_SOURCE),
            catalog=(AccountCatalogEntry("acct-1", "bank_account", ("XX1234",)),),
        ),
        BASE_SOURCE,
        persisted_source_event_keys=frozenset({"synthetic-source-event"}),
    )
    assert persisted.duplicate_assessment is not None
    assert persisted.duplicate_assessment.status == DuplicateStatus.ALREADY_PERSISTED
    assert "duplicate_already_persisted" in persisted.reason_codes


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize(
    "bad_account",
    [
        None,
        123,
        [],
        {"evidence": {"start_scalar": 38, "end_scalar": 44, "text": "XX1234"}},
        {
            "reference": "XX1234",
            "extra": 1,
            "evidence": {"start_scalar": 38, "end_scalar": 44, "text": "XX1234"},
        },
        {
            "reference": "",
            "evidence": {"start_scalar": 38, "end_scalar": 44, "text": "XX1234"},
        },
        {
            "reference": 1234,
            "evidence": {"start_scalar": 38, "end_scalar": 44, "text": "XX1234"},
        },
    ],
)
def test_account_structural_errors_emit_registered_reference_invalid_code(
    bad_account: object, strict: bool
) -> None:
    payload = _posted_dict(BASE_SOURCE)
    payload["account"] = bad_account
    with pytest.raises(ExtractionValidationError) as exc_info:
        parse_and_normalize_extraction(
            json.dumps(payload),
            BASE_SOURCE,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
            strict_span_coordinates=strict,
        )
    assert exc_info.value.reason_code == "extractor_account_reference_invalid"


@pytest.mark.parametrize("field", ["amount", "direction", "account", "counterparty"])
@pytest.mark.parametrize("bad_evidence", [None, 123, "INR 1,250.00", True, []])
def test_non_object_evidence_raises_extractor_evidence_invalid(
    field: str, bad_evidence: object
) -> None:
    payload = _posted_dict(
        "INR 1,250.00 was debited from account XX1234 at SHOP.",
        counterparty={
            "value": "SHOP",
            "evidence": _span("INR 1,250.00 was debited from account XX1234 at SHOP.", "SHOP"),
        },
    )
    source = "INR 1,250.00 was debited from account XX1234 at SHOP."
    field_obj = dict(payload[field])  # type: ignore[arg-type]
    field_obj["evidence"] = bad_evidence
    payload[field] = field_obj
    with pytest.raises(ExtractionValidationError) as exc_info:
        parse_and_normalize_extraction(
            json.dumps(payload),
            source,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
        )
    assert exc_info.value.reason_code == "extractor_evidence_invalid"


@pytest.mark.parametrize("strict", [False, True])
def test_full_source_surrogate_is_rejected_in_both_modes(strict: bool) -> None:
    tainted_source = "INR 75.00 debited XX1234\ud800"
    payload = _posted_dict(
        tainted_source,
        amount_text="INR 75.00",
        amount_value="75.00",
        direction_text="debited",
        account_text="XX1234",
    )
    with pytest.raises(ExtractionValidationError) as exc_info:
        parse_and_normalize_extraction(
            json.dumps(payload),
            tainted_source,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
            strict_span_coordinates=strict,
        )
    assert exc_info.value.reason_code == "extractor_evidence_out_of_bounds"

    with pytest.raises(ExtractionValidationError) as direct_exc:
        SourceSpan.from_source("INR 10 \ud800", 0, 3)
    assert direct_exc.value.reason_code == "extractor_evidence_out_of_bounds"


def test_large_integer_coordinates_and_strict_oob_precedence() -> None:
    multi_source = "INR 100.00 debited from XX1234; fee INR 100.00 on XX1234"
    for large_start, expected_start in [
        (2_147_483_648, 36),
        (10**25, 36),
        (-(10**25), 0),
    ]:
        span = SourceSpan.from_payload(
            {"start_scalar": large_start, "end_scalar": large_start + 10, "text": "INR 100.00"},
            multi_source,
            strict_coordinates=False,
        )
        assert span == SourceSpan(expected_start, expected_start + 10, "INR 100.00")

        with pytest.raises(ExtractionValidationError) as exc_info:
            SourceSpan.from_payload(
                {
                    "start_scalar": large_start,
                    "end_scalar": large_start + 10,
                    "text": "INR 100.00",
                },
                multi_source,
                strict_coordinates=True,
            )
        assert exc_info.value.reason_code == "extractor_evidence_out_of_bounds"

    with pytest.raises(ExtractionValidationError) as oob_exc:
        SourceSpan.from_payload(
            {"start_scalar": 0, "end_scalar": 999, "text": None},
            BASE_SOURCE,
            strict_coordinates=True,
        )
    assert oob_exc.value.reason_code == "extractor_evidence_out_of_bounds"


def test_collect_grounded_fields_retains_amount_on_invalid_currency_and_salvages_around_arrays() -> None:
    source = "INR 75.00 debited XX1234 at SHOP"
    for bad_currency in ("", None, 123):
        payload = _posted_dict(
            source,
            amount_text="INR 75.00",
            amount_value="75.00",
            currency=bad_currency,  # type: ignore[arg-type]
        )
        payload["direction"] = []
        fields = collect_grounded_extractor_fields(
            json.dumps(payload),
            source,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
        )
        by_field = {item.field: item for item in fields}
        assert list(by_field) == ["amount", "account"]
        assert by_field["amount"].validation_state == "grounded_only"
        assert by_field["amount"].originating_stage == "extractor_validation"
        assert by_field["amount"].normalized_value is None
        assert by_field["amount"].source_span == SourceSpan(0, 9, "INR 75.00")
        assert by_field["account"].validation_state == "valid"


def test_semantic_validation_precedence_checks_money_before_direction() -> None:
    source = "INR 75.00 account XX1234"
    invalid_amt_and_bad_dir = _posted_dict(
        source,
        amount_text="INR 75.00",
        amount_value="bad",
        direction_text="account",
        direction_value="transfer",
    )
    with pytest.raises(ExtractionValidationError) as exc_invalid:
        parse_and_normalize_extraction(
            json.dumps(invalid_amt_and_bad_dir),
            source,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
        )
    assert exc_invalid.value.reason_code == "extractor_amount_invalid"

    disagree_amt_and_bad_dir = _posted_dict(
        source,
        amount_text="INR 75.00",
        amount_value="99.00",
        direction_text="account",
        direction_value="transfer",
    )
    with pytest.raises(ExtractionValidationError) as exc_disagree:
        parse_and_normalize_extraction(
            json.dumps(disagree_amt_and_bad_dir),
            source,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
        )
    assert exc_disagree.value.reason_code == "extractor_amount_value_disagreement"


def test_currency_marker_word_boundary_and_trailing_zero_parity() -> None:
    # H-10: Words containing substring "rs" never trigger INR currency grounding.
    for text, amount_text, currency, primary in (
        ("USD 10.00 dollars was debited from account XX1234.", "USD 10.00 dollars", "USD", "INR"),
        ("EUR 10.00 transfers was debited from account XX1234.", "EUR 10.00 transfers", "EUR", "INR"),
        ("10.00 orders was debited from account XX1234.", "10.00 orders", "USD", "USD"),
        ("10.00 first was debited from account XX1234.", "10.00 first", "USD", "USD"),
    ):
        payload = _posted_dict(
            text, amount_text=amount_text, amount_value="10.00", currency=currency
        )
        parsed = parse_and_normalize_extraction(
            json.dumps(payload),
            text,
            primary_currency=primary,
            enabled_profile_ids=("core-en", "india"),
        )
        assert parsed.transaction is not None and parsed.transaction.currency == currency

    # False INR grounding via "dollars" fails when primary_currency is USD.
    false_inr_src = "10.00 dollars was debited from account XX1234."
    false_inr = _posted_dict(
        false_inr_src, amount_text="10.00 dollars", amount_value="10.00", currency="INR"
    )
    with pytest.raises(ExtractionValidationError, match="extractor_currency_invalid"):
        parse_and_normalize_extraction(
            json.dumps(false_inr),
            false_inr_src,
            primary_currency="USD",
            enabled_profile_ids=("core-en", "india"),
        )

    # Genuine Rs. / Rs500 / INR / ₹ markers ground INR.
    for rupee_src, amount_text in (
        ("Rs.500.00 was debited from account XX1234.", "Rs.500.00"),
        ("Rs 500.00 was debited from account XX1234.", "Rs 500.00"),
        ("₹500.00 was debited from account XX1234.", "₹500.00"),
    ):
        rupee_payload = _posted_dict(
            rupee_src, amount_text=amount_text, amount_value="500.00", currency="INR"
        )
        assert (
            parse_and_normalize_extraction(
                json.dumps(rupee_payload),
                rupee_src,
                primary_currency="USD",
                enabled_profile_ids=("core-en", "india"),
            ).transaction.currency
            == "INR"
        )

    # PAR-08: Trailing zeros beyond currency scale are rejected identically to Android/iOS.
    for bad_src, amt_text, val, cur in (
        ("INR 100.500 was debited from account XX1234.", "INR 100.500", "100.500", "INR"),
        ("JPY 100.00 was debited from account XX1234.", "JPY 100.00", "100.00", "JPY"),
    ):
        bad_payload = _posted_dict(bad_src, amount_text=amt_text, amount_value=val, currency=cur)
        with pytest.raises(ExtractionValidationError, match="extractor_amount_invalid"):
            parse_and_normalize_extraction(
                json.dumps(bad_payload),
                bad_src,
                primary_currency="INR",
                enabled_profile_ids=("core-en", "india"),
            )


def test_vpa_direction_whitespace_sender_family_and_epoch_guards() -> None:
    from pathlib import Path
    import jsonschema
    from pocketfinancer_sms.corpus.grouping import sender_family
    from pocketfinancer_sms.processing import processing_result_payload

    # PAR-09: VPA regex parity (allows digits after @, rejects punctuation-only local part).
    assert normalize_account_reference("9876543210@123bank") == "9876543210@123bank"
    assert normalize_account_reference("_.@okaxis") == ""

    # PAR-09: sender_family falls back to "unknown" after stripping empty/prefix-only senders.
    assert sender_family("") == "unknown"
    assert sender_family("   ") == "unknown"
    assert sender_family("VM-  ") == "unknown"

    # PAR-09: direction grounding collapses internal whitespace ("without  otp").
    ws_source = "Rs.650.00 without  otp Card x6719."
    ws_payload = _posted_dict(
        ws_source,
        amount_text="Rs.650.00",
        amount_value="650.00",
        direction_text="without  otp",
        direction_value="debit",
        account_text="x6719",
    )
    assert (
        parse_and_normalize_extraction(
            json.dumps(ws_payload),
            ws_source,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
        ).decision
        == "posted"
    )

    # INT-07 + PAR-09: empty raw_sender, negative epoch_ms, and bool epoch_ms fail safely.
    coord = _coordinator(lambda _req, _tok: '{"decision":"none"}', apply_prefilter=False)
    empty_sender_outcome = coord.process(
        source=BASE_SOURCE,
        raw_sender="",
        operation_id="11111111-1111-4111-8111-111111111111",
        operation_config_hash=CONFIG_HASH,
        received_at_epoch_ms=RECEIVED_AT,
        received_timestamp_provenance=TimestampProvenance.PLATFORM_RECEIVED,
        source_event_key="evt-empty-sender",
        idempotency_key="idem-empty-sender",
    )
    assert empty_sender_outcome.status == "tombstoned_none"

    result_schema = json.loads(
        (
            Path(__file__).resolve().parents[2]
            / "configs"
            / "sms_processing"
            / "schemas"
            / "processing-result.schema.json"
        ).read_text(encoding="utf-8")
    )
    for bad_epoch in (-5, True, False):
        bad_outcome = coord.process(
            source=BASE_SOURCE,
            raw_sender="AD-SYNTH",
            operation_id="11111111-1111-4111-8111-111111111111",
            operation_config_hash=CONFIG_HASH,
            received_at_epoch_ms=bad_epoch,  # type: ignore[arg-type]
            received_timestamp_provenance=TimestampProvenance.PLATFORM_RECEIVED,
            source_event_key="evt-bad-epoch",
            idempotency_key="idem-bad-epoch",
        )
        assert bad_outcome.status == "tombstoned_excluded"
        assert bad_outcome.reason_codes == ("invalid_input",)
        assert bad_outcome.received_at_epoch_ms == 0
        jsonschema.validate(processing_result_payload(bad_outcome), result_schema)


def test_flexible_whitespace_and_casefold_span_resolution_and_strict_mode() -> None:
    # Multi-line / multi-space / tab source matches collapsed single-space casefolded text
    # and returns verbatim source[orig_start:orig_end] with exact Unicode scalar indices.
    source = "💳 Alert:  INR\n  1,250.00\twas   DEBITED\nfrom   A/c   *4321   at   Cafe\n  Mart."
    payload = {
        "decision": "posted",
        "amount": {
            "value": "1250.00",
            "currency": "INR",
            "evidence": {"start_scalar": 0, "end_scalar": 0, "text": "inr 1,250.00"},
        },
        "direction": {
            "value": "debit",
            "evidence": {"start_scalar": 0, "end_scalar": 0, "text": "  was debited  "},
        },
        "account": {
            "reference": "*4321",
            "evidence": {"start_scalar": 0, "end_scalar": 0, "text": "a/c *4321"},
        },
        "counterparty": {
            "value": "Cafe Mart",
            "evidence": {"start_scalar": 0, "end_scalar": 0, "text": "cafe mart"},
        },
    }
    res = parse_and_normalize_extraction(
        json.dumps(payload),
        source,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    )
    assert res.transaction is not None
    assert res.transaction.amount_span.text == "INR\n  1,250.00"
    assert source[res.transaction.amount_span.start_scalar : res.transaction.amount_span.end_scalar] == "INR\n  1,250.00"
    assert res.transaction.direction_span.text == "was   DEBITED"
    assert res.transaction.account_span.text == "A/c   *4321"
    assert res.transaction.counterparty_span is not None
    assert res.transaction.counterparty_span.text == "Cafe\n  Mart"
    assert res.transaction.counterparty == "cafe mart"

    # Strict mode rejects flexible case/whitespace mismatch (and zero-length offsets).
    with pytest.raises(ExtractionValidationError, match="extractor_evidence_out_of_bounds"):
        parse_and_normalize_extraction(
            json.dumps(payload),
            source,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
            strict_span_coordinates=True,
        )
    valid_bound_flex = _posted_dict(source, amount_text="INR\n  1,250.00", amount_value="1250.00", direction_text="was   DEBITED", account_text="A/c   *4321")
    valid_bound_flex["amount"]["evidence"]["text"] = "inr\n  1,250.00"
    with pytest.raises(ExtractionValidationError, match="extractor_evidence_mismatch"):
        parse_and_normalize_extraction(
            json.dumps(valid_bound_flex),
            source,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
            strict_span_coordinates=True,
        )

    # Multi-occurrence flexible tie-breaking by start_scalar and negative start_scalar.
    multi_src = "Paid  to   ACME\nMART; ref  acme  mart."
    assert SourceSpan.from_payload(
        {"start_scalar": 25, "end_scalar": 35, "text": "acme mart"}, multi_src
    ) == SourceSpan(27, 37, "acme  mart")
    assert SourceSpan.from_payload(
        {"start_scalar": -1, "end_scalar": -1, "text": "acme mart"}, multi_src
    ) == SourceSpan(11, 20, "ACME\nMART")

    # Casefold expansion (ß -> ss) matches whole scalar and refuses mid-scalar split ("s").
    ss_src = "Straße 10"
    assert SourceSpan.from_payload(
        {"start_scalar": 0, "end_scalar": 0, "text": "strasse"}, ss_src
    ) == SourceSpan(0, 6, "Straße")
    with pytest.raises(ExtractionValidationError, match="extractor_evidence_mismatch"):
        SourceSpan.from_payload(
            {"start_scalar": 0, "end_scalar": 0, "text": "s 10"}, ss_src
        )


def test_account_grounding_reconciliation_non_strict_vs_strict() -> None:
    source = "Rs.500.00 debited from SYNTH Bank A/C *4321 on 28/11/26."

    # Case 1: account.evidence.text omits digits ("SYNTH Bank A/C") while reference has "*4321".
    omits_digits = _posted_dict(
        source,
        amount_text="Rs.500.00",
        amount_value="500.00",
        direction_text="debited",
        account_text="SYNTH Bank A/C",
        account_ref="*4321",
    )
    res = parse_and_normalize_extraction(
        json.dumps(omits_digits),
        source,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    )
    assert res.transaction is not None
    assert res.transaction.account_reference == "4321"
    assert res.transaction.account_span == SourceSpan(38, 43, "*4321")
    with pytest.raises(ExtractionValidationError, match="extractor_account_reference_invalid"):
        parse_and_normalize_extraction(
            json.dumps(omits_digits),
            source,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
            strict_span_coordinates=True,
        )

    # Case 2: account.evidence.text is empty "" while reference "*4321" grounds to source.
    empty_ev = _posted_dict(
        source,
        amount_text="Rs.500.00",
        amount_value="500.00",
        direction_text="debited",
        account_text="*4321",
    )
    empty_ev["account"]["evidence"] = {"start_scalar": 0, "end_scalar": 0, "text": ""}
    res_empty = parse_and_normalize_extraction(
        json.dumps(empty_ev),
        source,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    )
    assert res_empty.transaction is not None
    assert res_empty.transaction.account_reference == "4321"
    assert res_empty.transaction.account_span == SourceSpan(38, 43, "*4321")
    with pytest.raises(ExtractionValidationError, match="extractor_evidence_out_of_bounds"):
        parse_and_normalize_extraction(
            json.dumps(empty_ev),
            source,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
            strict_span_coordinates=True,
        )

    # Case 3: account.evidence.text is empty "" with VPA reference matching case-insensitively.
    vpa_src = "INR 200.00 credited to VPA User.Name@SynthBank."
    vpa_payload = _posted_dict(
        vpa_src,
        amount_text="INR 200.00",
        amount_value="200.00",
        direction_text="credited",
        direction_value="credit",
        account_text="User.Name@SynthBank",
        account_ref="user.name@synthbank",
    )
    vpa_payload["account"]["evidence"] = {"start_scalar": 0, "end_scalar": 0, "text": ""}
    res_vpa = parse_and_normalize_extraction(
        json.dumps(vpa_payload),
        vpa_src,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    )
    assert res_vpa.transaction is not None
    assert res_vpa.transaction.account_reference == "user.name@synthbank"
    assert res_vpa.transaction.account_span == SourceSpan(27, 46, "User.Name@SynthBank")

    # Case 4: account.evidence.text has contradictory digits -> never overridden.
    contradict = _posted_dict(
        "INR 500.00 debited from XX1234 and XX9999.",
        amount_text="INR 500.00",
        amount_value="500.00",
        direction_text="debited",
        account_text="XX1234",
        account_ref="XX9999",
    )
    with pytest.raises(ExtractionValidationError, match="extractor_account_reference_invalid"):
        parse_and_normalize_extraction(
            json.dumps(contradict),
            "INR 500.00 debited from XX1234 and XX9999.",
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
        )

    # Case 5: collect_grounded_extractor_fields also reconciles account span when another field fails.
    partial_omits = dict(omits_digits)
    partial_omits["direction"] = {
        "value": "debit",
        "evidence": {"start_scalar": 23, "end_scalar": 27, "text": "from"},
    }
    fields = collect_grounded_extractor_fields(
        json.dumps(partial_omits),
        source,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    )
    by_field = {item.field: item for item in fields}
    assert by_field["account"].validation_state == "valid"
    assert by_field["account"].source_span == SourceSpan(38, 43, "*4321")
    assert by_field["account"].normalized_value == "4321"


def test_counterparty_grounding_reconciliation_non_strict_vs_strict() -> None:
    source = "Sent Rs.250.00\nFrom SYNTH Bank A/C *4321\nTo ACME  CORP\nOn 28/11/26\nRef 998877"

    # Case 1: counterparty.value non-empty while evidence.text has extra trailing context.
    trailing = _posted_dict(
        source,
        amount_text="Rs.250.00",
        amount_value="250.00",
        direction_text="Sent",
        account_text="*4321",
        counterparty={
            "value": "acme corp",
            "evidence": _span(source, "ACME  CORP\nOn 28/11/26\nRef"),
        },
    )
    res = parse_and_normalize_extraction(
        json.dumps(trailing),
        source,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    )
    assert res.transaction is not None
    assert res.transaction.counterparty == "acme corp"
    assert res.transaction.counterparty_span == SourceSpan(44, 54, "ACME  CORP")
    with pytest.raises(ExtractionValidationError, match="extractor_counterparty_invalid"):
        parse_and_normalize_extraction(
            json.dumps(trailing),
            source,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
            strict_span_coordinates=True,
        )

    # Case 2: counterparty.value is "" with non-empty evidence.text -> absent (None) in non-strict.
    empty_val = _posted_dict(
        source,
        amount_text="Rs.250.00",
        amount_value="250.00",
        direction_text="Sent",
        account_text="*4321",
        counterparty={
            "value": "",
            "evidence": _span(source, "On 28/11/26"),
        },
    )
    res_absent = parse_and_normalize_extraction(
        json.dumps(empty_val),
        source,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    )
    assert res_absent.transaction is not None
    assert res_absent.transaction.counterparty is None
    assert res_absent.transaction.counterparty_span is None
    with pytest.raises(ExtractionValidationError, match="extractor_counterparty_invalid"):
        parse_and_normalize_extraction(
            json.dumps(empty_val),
            source,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
            strict_span_coordinates=True,
        )

    # Case 3: counterparty.value does NOT match inside evidence.text -> rejected.
    mismatch_cp = _posted_dict(
        source,
        amount_text="Rs.250.00",
        amount_value="250.00",
        direction_text="Sent",
        account_text="*4321",
        counterparty={
            "value": "OTHER SHOP",
            "evidence": _span(source, "ACME  CORP\nOn 28/11/26"),
        },
    )
    with pytest.raises(ExtractionValidationError, match="extractor_counterparty_invalid"):
        parse_and_normalize_extraction(
            json.dumps(mismatch_cp),
            source,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
        )

    # Case 4: collect_grounded_extractor_fields preserves tightened span & omits empty-value counterparty.
    partial_trailing = dict(trailing)
    partial_trailing["direction"] = {
        "value": "debit",
        "evidence": _span(source, "From"),
    }
    fields = collect_grounded_extractor_fields(
        json.dumps(partial_trailing),
        source,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    )
    by_field = {item.field: item for item in fields}
    assert by_field["counterparty"].validation_state == "valid"
    assert by_field["counterparty"].source_span == SourceSpan(44, 54, "ACME  CORP")

    partial_empty = dict(empty_val)
    partial_empty["direction"] = {
        "value": "debit",
        "evidence": _span(source, "From"),
    }
    fields_empty = collect_grounded_extractor_fields(
        json.dumps(partial_empty),
        source,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    )
    assert {item.field for item in fields_empty} == {"amount", "direction", "account"}
