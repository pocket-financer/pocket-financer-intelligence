"""Comprehensive Stage 1A tests for alert-pipeline/2 contracts, global money, reconciliation, and corpus."""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

from pocketfinancer_sms.account_resolution import (
    ResolutionStatus,
    normalize_account_alias,
)
from pocketfinancer_sms.analyzer import (
    ANALYSIS_CONTRACT_V3,
    ANALYZER_BEHAVIOR_V3,
    DeterministicSmsAnalyzer,
)
from pocketfinancer_sms.currency import ISO_MINOR_UNITS, CurrencyContext, parse_money
from pocketfinancer_sms.extractor import (
    APPLE_FLAT_FIELDS,
    EXTRACTOR_CONTRACT,
    EXTRACTOR_INPUT_CONTRACT,
    ExtractionValidationError,
    build_extractor_input,
    collect_grounded_extractor_fields,
    format_canonical_alert_text,
    parse_and_normalize_extraction,
    project_apple_fm_flat_output,
)
from pocketfinancer_sms.prefilter import POLICY_ID as PREFILTER_POLICY_ID
from pocketfinancer_sms.prefilter import prefilter
from pocketfinancer_sms.processing import ExtractionCoordinator
from pocketfinancer_sms.reconciliation import (
    AccountKind,
    CrossSourceMerger,
    EmbeddedTimeCue,
    ExistingTransaction,
    IncomingAlertEvent,
    LinkedSourceEvidence,
    MergeAction,
    StaleRevisionError,
    apply_merge,
    format_auto_account_display_name,
    resolve_or_create_catalog_account,
    should_upgrade_account,
)
from pocketfinancer_sms.types import CandidateKind, CurrencyProvenance, TimestampProvenance


ROOT = Path(__file__).resolve().parents[2]
CONFIGS = ROOT / "configs" / "sms_processing"
SHA = "a" * 64
OP_ID = "11111111-1111-4111-8111-111111111111"
T0 = 1_700_000_000_000


def _span(source: str, substring: str) -> dict[str, object]:
    start = source.index(substring)
    return {"start_scalar": start, "end_scalar": start + len(substring), "text": substring}


def test_thirty_three_currencies_comma_decimals_and_regional_prefixes() -> None:
    expected_codes = {
        "AED", "AUD", "BRL", "CAD", "CHF", "CNY", "CZK", "DKK", "EUR", "GBP", "HKD",
        "HUF", "IDR", "ILS", "INR", "JPY", "KRW", "MXN", "MYR", "NOK", "NZD", "PHP",
        "PLN", "RON", "SAR", "SEK", "SGD", "THB", "TRY", "TWD", "USD", "VND", "ZAR",
    }
    assert set(ISO_MINOR_UNITS) == expected_codes
    assert len(ISO_MINOR_UNITS) == 33
    assert ISO_MINOR_UNITS["JPY"] == 0
    assert ISO_MINOR_UNITS["KRW"] == 0
    assert ISO_MINOR_UNITS["VND"] == 0

    for code, scale in ISO_MINOR_UNITS.items():
        sample = "100" if scale == 0 else "12,50"
        parsed = parse_money(sample, currency=code, provenance=CurrencyProvenance.EXPLICIT_CODE)
        assert parsed.minor_units == (100 if scale == 0 else 1250)
        assert parsed.currency == code

    assert parse_money("1.250,50", currency="EUR", provenance=CurrencyProvenance.EXPLICIT_CODE).minor_units == 125_050
    assert parse_money("1 250,50", currency="EUR", provenance=CurrencyProvenance.EXPLICIT_CODE).minor_units == 125_050
    assert parse_money("1\u00a0250,50", currency="EUR", provenance=CurrencyProvenance.EXPLICIT_CODE).minor_units == 125_050
    assert parse_money("1,250.50", currency="USD", provenance=CurrencyProvenance.EXPLICIT_CODE).minor_units == 125_050
    assert parse_money("1,25,000.00", currency="INR", provenance=CurrencyProvenance.EXPLICIT_CODE).minor_units == 12_500_000

    with pytest.raises(ValueError, match="precision"):
        parse_money("10,50", currency="KRW", provenance=CurrencyProvenance.EXPLICIT_CODE)

    regional_cases = [
        ("Paid S$14.80 at Hawker", "S$14.80", "14.80", "SGD", "INR"),
        ("Spent A$34.50 at Bakery", "A$34.50", "34.50", "AUD", "INR"),
        ("Paid C$62.40 at Roasters", "C$62.40", "62.40", "CAD", "INR"),
        ("Spent HK$120.00 at Harbor", "HK$120.00", "120.00", "HKD", "INR"),
        ("Spent NZ$27.50 at Kiwi Deli", "NZ$27.50", "27.50", "NZD", "INR"),
        ("Paid R$49,90 at Padaria", "R$49,90", "49.90", "BRL", "INR"),
        ("Spent Fr. 18.50 at Alpine", "Fr. 18.50", "18.50", "CHF", "INR"),
        ("Paid 12,50 € at Boulangerie", "12,50 €", "12.50", "EUR", "USD"),
        ("Paid 1.250,50 € at Shop", "1.250,50 €", "1250.50", "EUR", "USD"),
    ]
    for msg, amt_text, amt_val, currency, primary in regional_cases:
        verb = msg.split()[0]
        payload = {
            "decision": "posted",
            "amount": {"value": amt_val, "currency": currency, "evidence": _span(msg, amt_text)},
            "direction": {"value": "debit", "evidence": _span(msg, verb)},
            "account": None,
            "counterparty": None,
        }
        res = parse_and_normalize_extraction(
            json.dumps(payload, ensure_ascii=False),
            msg,
            primary_currency=primary,
            enabled_profile_ids=("core-en", "india"),
            strict_span_coordinates=True,
        )
        assert res.transaction is not None
        assert res.transaction.currency == currency


def test_dual_currency_fx_accepts_primary_span_and_rejects_multi_number_span() -> None:
    msg = "[Revolut]\nSpent $20.00 (approx ₹1,710.40) at Cloud Host"
    good = {
        "decision": "posted",
        "amount": {"value": "20.00", "currency": "USD", "evidence": _span(msg, "$20.00")},
        "direction": {"value": "debit", "evidence": _span(msg, "Spent")},
        "account": None,
        "counterparty": {"value": "Cloud Host", "evidence": _span(msg, "Cloud Host")},
    }
    res = parse_and_normalize_extraction(
        json.dumps(good, ensure_ascii=False),
        msg,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
        strict_span_coordinates=True,
    )
    assert res.transaction is not None
    assert res.transaction.minor_units == 2000
    assert res.transaction.currency == "USD"

    bad_currency = {
        "decision": "posted",
        "amount": {
            "value": "20.00",
            "currency": "USD",
            "evidence": _span(msg, "$20.00 (approx ₹1,710.40)"),
        },
        "direction": {"value": "debit", "evidence": _span(msg, "Spent")},
        "account": None,
        "counterparty": None,
    }
    with pytest.raises(ExtractionValidationError, match="extractor_currency_invalid"):
        parse_and_normalize_extraction(
            json.dumps(bad_currency, ensure_ascii=False),
            msg,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
            strict_span_coordinates=True,
        )

    msg_two_nums = "[Revolut]\nSpent $20.00 (approx 1,710.40) at Cloud Host"
    bad_multi_num = {
        "decision": "posted",
        "amount": {
            "value": "20.00",
            "currency": "USD",
            "evidence": _span(msg_two_nums, "$20.00 (approx 1,710.40)"),
        },
        "direction": {"value": "debit", "evidence": _span(msg_two_nums, "Spent")},
        "account": None,
        "counterparty": None,
    }
    with pytest.raises(ExtractionValidationError, match="extractor_amount_invalid"):
        parse_and_normalize_extraction(
            json.dumps(bad_multi_num, ensure_ascii=False),
            msg_two_nums,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
            strict_span_coordinates=True,
        )


def test_prefilter_v2_redacted_group_summary_and_currency_neutral_rules() -> None:
    assert PREFILTER_POLICY_ID == "pocketfinancer.alert-prefilter/2"
    assert prefilter("Sensitive notification content hidden") == ("exclude", "os_sensitive_redacted") or prefilter("Sensitive notification content hidden").reason == "os_sensitive_redacted"
    assert prefilter("[Chase]\nSensitive notification content hidden").reason == "os_sensitive_redacted"
    assert prefilter("[Google Pay]\n3 new notifications").reason == "notification_group_summary"
    assert prefilter("[Chase]\nChase\n2 new messages").reason == "notification_group_summary"
    assert prefilter("[Venmo]\nAlex has requested $45.00 from you.").reason == "collect_or_mandate_request"
    assert prefilter("Sam requested €20.00 from you.").reason == "collect_or_mandate_request"
    assert prefilter("[Google Wallet]\nStarbucks\n$5.75 · Visa ••1234").decision == "pass"
    assert prefilter("[Revolut]\nPaid 12,50 € at Boulangerie").decision == "pass"


def test_analyzer_v3_extracts_reference_ids_embedded_timestamps_and_global_amounts() -> None:
    analyzer = DeterministicSmsAnalyzer(
        CurrencyContext("EUR", ("core-en", "india")),
        analysis_contract=ANALYSIS_CONTRACT_V3,
    )
    source = (
        "Sent Rs. 450.00 from A/c XX4821 to Sharma Tea on 10-Nov-26 at 14:02:15 "
        "UPI Ref No 412345678901; FX ref 12,50 €"
    )
    analysis = analyzer.analyze(
        source,
        operation_id=OP_ID,
        operation_config_hash=SHA,
        source_timestamp_epoch_ms=T0,
        source_timestamp_provenance=TimestampProvenance.PLATFORM_RECEIVED,
    )
    assert analysis.contract == ANALYSIS_CONTRACT_V3
    assert analysis.metadata["analyzer_behavior_version"] == ANALYZER_BEHAVIOR_V3

    refs = analysis.metadata["reference_ids"]
    assert len(refs) == 1
    assert refs[0]["ref_type"] == "utr_12d"
    assert refs[0]["value"] == "412345678901"

    timestamps = analysis.metadata["embedded_timestamps"]
    assert len(timestamps) == 1
    assert timestamps[0]["precision"] == "datetime"
    assert timestamps[0]["normalized_iso"] == "2026-11-10T14:02:15+00:00"
    assert timestamps[0]["epoch_ms"] is not None

    amounts = [c for c in analysis.candidates_of(CandidateKind.AMOUNT) if not c.explicit_absence]
    assert {(c.value["currency"], c.value["minor_units"]) for c in amounts} == {
        ("INR", 45_000),
        ("EUR", 1250),
    }

    schema = json.loads((CONFIGS / "schemas" / "sms-analysis.schema.json").read_text(encoding="utf-8"))
    jsonschema.validate(analysis.to_dict(), schema)


def test_nullable_account_wallet_debit_and_app_header_grounding() -> None:
    # 1. Digit-less GPay notification -> account: null & [Google Pay] header grounding
    gpay_msg = format_canonical_alert_text(
        "Paid ₹40 to Sharma Tea",
        source_channel="app_notification",
        source_app_display_name="Google Pay",
    )
    assert gpay_msg == "[Google Pay]\nPaid ₹40 to Sharma Tea"

    null_acct_payload = {
        "decision": "posted",
        "amount": {"value": "40", "currency": "INR", "evidence": _span(gpay_msg, "₹40")},
        "direction": {"value": "debit", "evidence": _span(gpay_msg, "Paid")},
        "account": None,
        "counterparty": {"value": "Sharma Tea", "evidence": _span(gpay_msg, "Sharma Tea")},
    }
    res_null = parse_and_normalize_extraction(
        json.dumps(null_acct_payload, ensure_ascii=False),
        gpay_msg,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
        strict_span_coordinates=True,
    )
    assert res_null.transaction is not None
    assert res_null.transaction.account_reference is None
    assert res_null.transaction.account_span is None

    # Apple FM flat projection with empty account* fields -> account: None
    flat = {
        key: "" if not key.endswith(("Start", "End")) else 0 for key in APPLE_FLAT_FIELDS
    }
    flat.update(
        {
            "decision": "posted",
            "amountValue": "40",
            "amountCurrency": "INR",
            "amountStart": gpay_msg.index("₹40"),
            "amountEnd": gpay_msg.index("₹40") + 3,
            "amountText": "₹40",
            "directionValue": "debit",
            "directionStart": gpay_msg.index("Paid"),
            "directionEnd": gpay_msg.index("Paid") + 4,
            "directionText": "Paid",
        }
    )
    projected = project_apple_fm_flat_output(flat)
    assert projected["account"] is None
    jsonschema.validate(
        projected,
        json.loads((CONFIGS / "schemas" / "sms-extractor.schema.json").read_text(encoding="utf-8")),
    )

    # 2. Tap-word grounded [<App Name>] header grounds Account
    header_acct_payload = dict(null_acct_payload)
    header_acct_payload["account"] = {
        "reference": "Google Pay",
        "evidence": _span(gpay_msg, "Google Pay"),
    }
    res_hdr = parse_and_normalize_extraction(
        json.dumps(header_acct_payload, ensure_ascii=False),
        gpay_msg,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
        strict_span_coordinates=True,
    )
    assert res_hdr.transaction is not None
    assert res_hdr.transaction.account_reference == "app:google pay"
    assert res_hdr.transaction.account_span is not None
    assert res_hdr.transaction.account_span.text == "Google Pay"

    # Non-header app text in plain SMS does NOT ground Account
    plain_sms = "Paid ₹40 to Sharma Tea via Google Pay."
    bad_sms_acct = {
        "decision": "posted",
        "amount": {"value": "40", "currency": "INR", "evidence": _span(plain_sms, "₹40")},
        "direction": {"value": "debit", "evidence": _span(plain_sms, "Paid")},
        "account": {"reference": "Google Pay", "evidence": _span(plain_sms, "Google Pay")},
        "counterparty": None,
    }
    with pytest.raises(ExtractionValidationError, match="extractor_account_reference_invalid"):
        parse_and_normalize_extraction(
            json.dumps(bad_sms_acct, ensure_ascii=False),
            plain_sms,
            primary_currency="INR",
            enabled_profile_ids=("core-en", "india"),
            strict_span_coordinates=True,
        )

    # 3. Verb-free [Google Wallet] tap banner grounds Direction.DEBIT, unless refund/decline present
    wallet_msg = format_canonical_alert_text(
        "$5.75 · Visa ••1234",
        source_channel="app_notification",
        source_app_display_name="Google Wallet",
        title="Starbucks",
    )
    wallet_payload = {
        "decision": "posted",
        "amount": {"value": "5.75", "currency": "USD", "evidence": _span(wallet_msg, "$5.75")},
        "direction": {"value": "debit", "evidence": _span(wallet_msg, "[Google Wallet]")},
        "account": {"reference": "Visa ••1234", "evidence": _span(wallet_msg, "Visa ••1234")},
        "counterparty": {"value": "Starbucks", "evidence": _span(wallet_msg, "Starbucks")},
    }
    res_wallet = parse_and_normalize_extraction(
        json.dumps(wallet_payload, ensure_ascii=False),
        wallet_msg,
        primary_currency="USD",
        enabled_profile_ids=("core-en",),
        strict_span_coordinates=True,
    )
    assert res_wallet.transaction is not None
    assert res_wallet.transaction.account_reference == "1234"

    wallet_declined = "[Google Wallet]\nPayment declined\n$5.75 · Visa ••1234"
    bad_wallet_debit = {
        "decision": "posted",
        "amount": {"value": "5.75", "currency": "USD", "evidence": _span(wallet_declined, "$5.75")},
        "direction": {"value": "debit", "evidence": _span(wallet_declined, "[Google Wallet]")},
        "account": {"reference": "Visa ••1234", "evidence": _span(wallet_declined, "Visa ••1234")},
        "counterparty": None,
    }
    with pytest.raises(ExtractionValidationError, match="extractor_direction_invalid"):
        parse_and_normalize_extraction(
            json.dumps(bad_wallet_debit, ensure_ascii=False),
            wallet_declined,
            primary_currency="USD",
            enabled_profile_ids=("core-en",),
            strict_span_coordinates=True,
        )

    # Partial field collection handles account: null cleanly
    partial = dict(null_acct_payload)
    partial["direction"] = {"value": "debit", "evidence": _span(gpay_msg, "to")}
    collected = collect_grounded_extractor_fields(
        json.dumps(partial, ensure_ascii=False),
        gpay_msg,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
    )
    assert {f.field for f in collected} == {"amount", "direction", "counterparty"}


def test_build_extractor_input_v2_metadata_and_coordinator_auto_account_creation() -> None:
    analyzer = DeterministicSmsAnalyzer(
        CurrencyContext("INR", ("core-en", "india")),
        analysis_contract=ANALYSIS_CONTRACT_V3,
    )
    msg = format_canonical_alert_text(
        "Paid ₹45 to Sharma Tea",
        source_channel="app_notification",
        source_app_display_name="Google Pay",
    )
    analysis = analyzer.analyze(msg, operation_id=OP_ID, operation_config_hash=SHA)
    req = build_extractor_input(
        msg,
        analysis,
        sender_family="app:google_pay",
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
        source_channel="app_notification",
        source_app_id="com.google.android.apps.nbu.paisa.user",
        source_app_display_name="Google Pay",
    )
    assert req["contract"] == EXTRACTOR_INPUT_CONTRACT
    assert req["output_contract"] == EXTRACTOR_CONTRACT
    assert req["source_channel"] == "app_notification"
    assert req["source_app_id"] == "com.google.android.apps.nbu.paisa.user"
    assert req["source_app_display_name"] == "Google Pay"
    input_schema = json.loads(
        (CONFIGS / "schemas" / "sms-extractor-input.schema.json").read_text(encoding="utf-8")
    )
    jsonschema.validate(req, input_schema)

    model_output = json.dumps(
        {
            "decision": "posted",
            "amount": {"value": "45", "currency": "INR", "evidence": _span(msg, "₹45")},
            "direction": {"value": "debit", "evidence": _span(msg, "Paid")},
            "account": None,
            "counterparty": {"value": "Sharma Tea", "evidence": _span(msg, "Sharma Tea")},
        }
    )
    coordinator = ExtractionCoordinator(
        analyzer,
        lambda _req, _tok: model_output,
        primary_currency="INR",
        enabled_profile_ids=("core-en", "india"),
        allows_automatic_account_creation=True,
        allows_source_app_account_fallback=True,
    )
    outcome = coordinator.process(
        source=msg,
        raw_sender="Google Pay",
        operation_id=OP_ID,
        operation_config_hash=SHA,
        received_at_epoch_ms=T0,
        received_timestamp_provenance=TimestampProvenance.PLATFORM_RECEIVED,
        source_event_key="gpay-evt-1",
        idempotency_key="gpay-idem-1",
        source_channel="app_notification",
        source_app_id="com.google.android.apps.nbu.paisa.user",
        source_app_display_name="Google Pay",
    )
    assert outcome.status == "eligible"
    assert outcome.account_resolution is not None
    assert outcome.account_resolution.status == ResolutionStatus.UNIQUELY_RESOLVED
    assert outcome.account_resolution.normalized_reference == "app:com.google.android.apps.nbu.paisa.user"
    assert len(coordinator.account_catalog) == 1
    assert coordinator.account_catalog[0].account_type == "payment_app"


def test_auto_account_display_and_upgrade_precedence() -> None:
    assert should_upgrade_account(AccountKind.PAYMENT_APP, AccountKind.WALLET_PASS)
    assert should_upgrade_account(AccountKind.WALLET_PASS, AccountKind.CARD)
    assert should_upgrade_account(AccountKind.PAYMENT_APP, AccountKind.BANK_ACCOUNT)
    assert not should_upgrade_account(AccountKind.BANK_ACCOUNT, AccountKind.CARD)
    assert not should_upgrade_account(AccountKind.BANK_ACCOUNT, AccountKind.PAYMENT_APP)
    assert not should_upgrade_account(AccountKind.WALLET_PASS, AccountKind.PAYMENT_APP)

    assert (
        format_auto_account_display_name(
            account_reference="XX4821",
            account_kind=AccountKind.BANK_ACCOUNT,
            sender_hint="AX-HDFCBK",
        )
        == "HDFC ··4821"
    )
    assert (
        format_auto_account_display_name(
            account_reference=None,
            account_kind=AccountKind.PAYMENT_APP,
            source_app_display_name="Monzo",
        )
        == "Monzo"
    )
    assert normalize_account_alias("app:Google Pay") == "app:google pay"
    assert normalize_account_alias("wallet_pass:Chase Sapphire") == "wallet_pass:chase sapphire"

    res, created = resolve_or_create_catalog_account(
        account_reference="XX4821",
        catalog=(),
        source_channel="sms",
        sender_hint="AX-HDFCBK",
    )
    assert res.status == ResolutionStatus.UNIQUELY_RESOLVED
    assert created is not None and created.account_type == "bank_account"
    res2, created2 = resolve_or_create_catalog_account(
        account_reference="4821",
        catalog=(created,),
        source_channel="sms",
        sender_hint="AX-HDFCBK",
    )
    assert res2.account_id == created.account_id
    assert created2 is None


def test_four_signal_cross_source_merger_and_human_edit_preservation() -> None:
    merger = CrossSourceMerger()
    gpay_acct = "acct_gpay"
    hdfc_acct = "acct_hdfc_4821"

    def existing_gpay(
        *,
        event_ms: int = T0,
        counterparty: str | None = "Sharma Tea",
        refs: tuple[str, ...] = (),
        is_edited: bool = False,
        edited_fields: frozenset[str] = frozenset(),
        acct_id: str = gpay_acct,
        acct_kind: AccountKind = AccountKind.PAYMENT_APP,
        acct_name: str = "Google Pay",
    ) -> ExistingTransaction:
        return ExistingTransaction(
            transaction_id="txn-1",
            revision_id=1,
            event_epoch_ms=event_ms,
            minor_units=4500,
            currency="INR",
            direction="debit",
            account_id=acct_id,
            account_kind=acct_kind,
            account_display_name=acct_name,
            counterparty=counterparty,
            is_edited=is_edited,
            user_edited_fields=edited_fields,
            linked_sources=(
                LinkedSourceEvidence(
                    source_id="src-gpay-1",
                    source_channel="app_notification",
                    source_app_key="com.google.android.apps.nbu.paisa.user",
                    received_at_epoch_ms=event_ms,
                    reference_ids=refs,
                ),
            ),
            reference_ids=refs,
        )

    # Signal 1: 7-day UTR match upgrades payment_app -> bank_account
    prior_utr = existing_gpay(refs=("412345678901",))
    delayed_sms_utr = IncomingAlertEvent(
        source_id="src-hdfc-1",
        idempotency_key="idem-hdfc-1",
        source_channel="sms",
        source_app_key="hdfcbk",
        received_at_epoch_ms=T0 + 5 * 86_400_000,
        minor_units=4500,
        currency="INR",
        direction="debit",
        account_id=hdfc_acct,
        account_kind=AccountKind.BANK_ACCOUNT,
        account_display_name="HDFC ··4821",
        counterparty=None,
        reference_ids=("412345678901",),
    )
    d1 = merger.evaluate(delayed_sms_utr, [prior_utr])
    assert d1.action == MergeAction.AUTO_MERGE
    assert d1.signal == "signal_1_utr_match"
    assert d1.account_upgraded is True
    assert d1.merged_account_id == hdfc_acct
    assert d1.merged_account_display_name == "HDFC ··4821"

    # Disjoint UTRs within 5 min stay separate
    other_utr = IncomingAlertEvent(
        source_id="src-hdfc-2",
        idempotency_key="idem-hdfc-2",
        source_channel="sms",
        source_app_key="hdfcbk",
        received_at_epoch_ms=T0 + 10_000,
        minor_units=4500,
        currency="INR",
        direction="debit",
        account_id=hdfc_acct,
        account_kind=AccountKind.BANK_ACCOUNT,
        account_display_name="HDFC ··4821",
        counterparty="Sharma Tea",
        reference_ids=("999999999999",),
    )
    assert merger.evaluate(other_utr, [prior_utr]).action == MergeAction.CREATE_NEW

    # Signal 2: 4-hour delayed SMS with embedded timestamp matches within ±5m
    prior_no_utr = existing_gpay()
    delayed_sms_time = IncomingAlertEvent(
        source_id="src-hdfc-time",
        idempotency_key="idem-hdfc-time",
        source_channel="sms",
        source_app_key="hdfcbk",
        received_at_epoch_ms=T0 + 4 * 3_600_000,
        minor_units=4500,
        currency="INR",
        direction="debit",
        account_id=hdfc_acct,
        account_kind=AccountKind.BANK_ACCOUNT,
        account_display_name="HDFC ··4821",
        counterparty=None,
        embedded_timestamps=(EmbeddedTimeCue("datetime", epoch_ms=T0 + 60_000),),
    )
    d2 = merger.evaluate(delayed_sms_time, [prior_no_utr])
    assert d2.action == MergeAction.AUTO_MERGE
    assert d2.signal == "signal_2_embedded_timestamp"

    # Signal 3: <= 5 min Wallet + Bank push pair merges & upgrades account
    wallet_prior = ExistingTransaction(
        transaction_id="txn-wallet",
        revision_id=1,
        event_epoch_ms=T0,
        minor_units=575,
        currency="USD",
        direction="debit",
        account_id="acct_wallet",
        account_kind=AccountKind.WALLET_PASS,
        account_display_name="Chase Sapphire",
        counterparty="Starbucks",
        linked_sources=(
            LinkedSourceEvidence(
                source_id="src-wallet-1",
                source_channel="app_notification",
                source_app_key="com.google.android.apps.walletnfcrel",
                received_at_epoch_ms=T0,
            ),
        ),
    )
    chase_push = IncomingAlertEvent(
        source_id="src-chase-1",
        idempotency_key="idem-chase-1",
        source_channel="app_notification",
        source_app_key="com.chase.sig.android",
        received_at_epoch_ms=T0 + 10_000,
        minor_units=575,
        currency="USD",
        direction="debit",
        account_id="acct_chase_1234",
        account_kind=AccountKind.CARD,
        account_display_name="Chase ··1234",
        counterparty="Starbucks",
    )
    d3 = merger.evaluate(chase_push, [wallet_prior])
    assert d3.action == MergeAction.AUTO_MERGE
    assert d3.signal == "signal_3_tight_window"
    assert d3.merged_account_display_name == "Chase ··1234"

    # Signal 4a: 12-hour counterparty-corroborated pair auto-merges
    cp_delayed = IncomingAlertEvent(
        source_id="src-email-1",
        idempotency_key="idem-email-1",
        source_channel="email_notification",
        source_app_key="com.google.android.gm",
        received_at_epoch_ms=T0 + 12 * 3_600_000,
        minor_units=4500,
        currency="INR",
        direction="debit",
        account_id=hdfc_acct,
        account_kind=AccountKind.BANK_ACCOUNT,
        account_display_name="HDFC ··4821",
        counterparty="SHARMA TEA STALL",
    )
    d4a = merger.evaluate(cp_delayed, [prior_no_utr])
    assert d4a.action == MergeAction.AUTO_MERGE
    assert d4a.signal == "signal_4a_counterparty_corroborated"

    # Signal 4b: 2-hour delayed pair with different/missing counterparty -> Review prompt
    ambiguous_delayed = IncomingAlertEvent(
        source_id="src-email-2",
        idempotency_key="idem-email-2",
        source_channel="email_notification",
        source_app_key="com.google.android.gm",
        received_at_epoch_ms=T0 + 2 * 3_600_000,
        minor_units=4500,
        currency="INR",
        direction="debit",
        account_id=hdfc_acct,
        account_kind=AccountKind.BANK_ACCOUNT,
        account_display_name="HDFC ··4821",
        counterparty=None,
    )
    d4b = merger.evaluate(ambiguous_delayed, [prior_no_utr])
    assert d4b.action == MergeAction.REVIEW_DELAYED_CROSS_SOURCE
    assert d4b.reason_code == "duplicate_possible_delayed"

    # > 6h without UTR, embedded time, or counterparty -> distinct new transaction
    too_late = IncomingAlertEvent(
        source_id="src-email-3",
        idempotency_key="idem-email-3",
        source_channel="email_notification",
        source_app_key="com.google.android.gm",
        received_at_epoch_ms=T0 + 8 * 3_600_000,
        minor_units=4500,
        currency="INR",
        direction="debit",
        account_id=hdfc_acct,
        account_kind=AccountKind.BANK_ACCOUNT,
        account_display_name="HDFC ··4821",
        counterparty="Other Merchant",
    )
    assert merger.evaluate(too_late, [prior_no_utr]).action == MergeAction.CREATE_NEW

    # Same-source duplicate within 5 min goes to Review; > 5 min stays distinct
    same_source_quick = IncomingAlertEvent(
        source_id="src-gpay-2",
        idempotency_key="idem-gpay-2",
        source_channel="app_notification",
        source_app_key="com.google.android.apps.nbu.paisa.user",
        received_at_epoch_ms=T0 + 60_000,
        minor_units=4500,
        currency="INR",
        direction="debit",
        account_id=gpay_acct,
        account_kind=AccountKind.PAYMENT_APP,
        account_display_name="Google Pay",
        counterparty="Sharma Tea",
    )
    assert merger.evaluate(same_source_quick, [prior_no_utr]).action == MergeAction.REVIEW_SAME_SOURCE_DUPLICATE

    same_source_later = IncomingAlertEvent(
        source_id="src-gpay-3",
        idempotency_key="idem-gpay-3",
        source_channel="app_notification",
        source_app_key="com.google.android.apps.nbu.paisa.user",
        received_at_epoch_ms=T0 + 400_000,
        minor_units=4500,
        currency="INR",
        direction="debit",
        account_id=gpay_acct,
        account_kind=AccountKind.PAYMENT_APP,
        account_display_name="Google Pay",
        counterparty="Sharma Tea",
    )
    assert merger.evaluate(same_source_later, [prior_no_utr]).action == MergeAction.CREATE_NEW

    # Human-edited field lock preservation + optimistic revision check + linked evidence attachment
    human_edited = existing_gpay(
        counterparty="My Morning Chai",
        is_edited=True,
        edited_fields=frozenset({"counterparty", "account"}),
        acct_id="acct_user_chosen",
        acct_kind=AccountKind.PAYMENT_APP,
        acct_name="User Preferred App",
    )
    tight_sms = IncomingAlertEvent(
        source_id="src-hdfc-tight",
        idempotency_key="idem-hdfc-tight",
        source_channel="sms",
        source_app_key="hdfcbk",
        received_at_epoch_ms=T0 + 15_000,
        minor_units=4500,
        currency="INR",
        direction="debit",
        account_id=hdfc_acct,
        account_kind=AccountKind.BANK_ACCOUNT,
        account_display_name="HDFC ··4821",
        counterparty="SHARMA TEA",
    )
    d_locked = merger.evaluate(tight_sms, [human_edited])
    assert d_locked.action == MergeAction.AUTO_MERGE
    assert d_locked.preserved_user_edited_fields == ("account", "counterparty")
    merged = apply_merge(human_edited, tight_sms, d_locked, expected_revision_id=1)
    assert merged.counterparty == "My Morning Chai"
    assert merged.account_id == "acct_user_chosen"
    assert len(merged.linked_sources) == 2
    assert merged.revision_id == 2
    with pytest.raises(StaleRevisionError):
        apply_merge(merged, tight_sms, d_locked, expected_revision_id=1)

    # Deleted merged transaction tombstone prevents resurrection on 7-day resync
    tomb = merger.evaluate(
        delayed_sms_utr, [], deleted_source_ids=frozenset({"src-hdfc-1"})
    )
    assert tomb.action == MergeAction.TOMBSTONED_DELETED


def test_app_catalog_and_global_alerts_evaluation_corpus() -> None:
    catalog = json.loads((CONFIGS / "profiles" / "app-catalog.json").read_text(encoding="utf-8"))
    assert catalog["contract"] == "pocketfinancer.app-catalog/1"
    apps = catalog["apps"]
    assert len(apps) >= 50
    ids = [app["app_id"] for app in apps]
    assert len(ids) == len(set(ids))
    by_pkg = {pkg: app["display_name"] for app in apps for pkg in app["android_packages"]}
    assert by_pkg["com.google.android.apps.nbu.paisa.user"] == "Google Pay"
    assert by_pkg["com.phonepe.app"] == "PhonePe"
    assert by_pkg["com.google.android.apps.walletnfcrel"] == "Google Wallet"
    assert by_pkg["co.uk.getmondo"] == "Monzo"
    assert by_pkg["com.revolut.revolut"] == "Revolut"
    assert by_pkg["com.chase.sig.android"] == "Chase"

    gbnf = (CONFIGS / "grammars" / "sms-extractor.gbnf").read_text(encoding="utf-8")
    assert '(account | "null")' in gbnf

    eval_data = json.loads(
        (CONFIGS / "evaluations" / "global-alerts-v1.json").read_text(encoding="utf-8")
    )
    vectors = eval_data["vectors"]
    assert len(vectors) >= 300
    assert eval_data["vector_count"] == len(vectors)
    extractor_schema = json.loads(
        (CONFIGS / "schemas" / "sms-extractor.schema.json").read_text(encoding="utf-8")
    )
    for vec in vectors:
        gold = vec["gold"]
        jsonschema.validate(gold, extractor_schema)
        if gold["decision"] == "posted":
            assert prefilter(vec["message"]).decision == "pass", vec["id"]
            res = parse_and_normalize_extraction(
                json.dumps(gold, ensure_ascii=False),
                vec["message"],
                primary_currency=vec["primary_currency"],
                enabled_profile_ids=("core-en", "india"),
                strict_span_coordinates=True,
            )
            assert res.decision == "posted", vec["id"]
