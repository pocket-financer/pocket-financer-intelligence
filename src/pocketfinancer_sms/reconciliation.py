"""Pure auto-account resolution, upgrade precedence, and 4-signal cross-source reconciliation."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Literal

from .account_resolution import (
    AccountCatalogEntry,
    ExtractorAccountResolution,
    ResolutionStatus,
    normalize_account_alias,
    resolve_account,
)


class AccountKind(StrEnum):
    BANK_ACCOUNT = "bank_account"
    CARD = "card"
    VPA = "vpa"
    WALLET_PASS = "wallet_pass"
    PAYMENT_APP = "payment_app"


ACCOUNT_KIND_RANK: dict[AccountKind, int] = {
    AccountKind.BANK_ACCOUNT: 4,
    AccountKind.CARD: 4,
    AccountKind.VPA: 3,
    AccountKind.WALLET_PASS: 2,
    AccountKind.PAYMENT_APP: 1,
}


def should_upgrade_account(current_kind: AccountKind | None, incoming_kind: AccountKind | None) -> bool:
    """Upgrade precedence: bank_account | card > vpa > wallet_pass > payment_app."""
    if incoming_kind is None:
        return False
    if current_kind is None:
        return True
    return ACCOUNT_KIND_RANK[incoming_kind] > ACCOUNT_KIND_RANK[current_kind]


_BANK_HINT_MAP: tuple[tuple[str, str], ...] = (
    ("HDFC", "HDFC"),
    ("ICICI", "ICICI"),
    ("SBI", "SBI"),
    ("AXIS", "Axis"),
    ("KOTAK", "Kotak"),
    ("IDFC", "IDFC FIRST"),
    ("INDUS", "IndusInd"),
    ("YESB", "Yes Bank"),
    ("FED", "Federal Bank"),
    ("RBL", "RBL"),
    ("CHASE", "Chase"),
    ("AMEX", "Amex"),
    ("CITI", "Citi"),
    ("BOFA", "Bank of America"),
    ("CAPONE", "Capital One"),
    ("HSBC", "HSBC"),
    ("MONZO", "Monzo"),
    ("REVOLUT", "Revolut"),
    ("WISE", "Wise"),
)

_DLT_SENDER_PREFIX = re.compile(r"^[A-Z]{2}-(?P<body>[A-Z0-9_-]+)$")
_CARD_SENDER_CUE = re.compile(r"\b(?:card|crd|cc|dc|visa|mastercard|amex|rupay)\b", re.IGNORECASE)
_COUNTERPARTY_NOISE = frozenset(
    {
        "pvt",
        "ltd",
        "limited",
        "inc",
        "llc",
        "llp",
        "corp",
        "co",
        "india",
        "payments",
        "payment",
        "pay",
        "services",
        "service",
        "online",
        "retail",
        "store",
        "shop",
        "the",
        "and",
        "of",
        "upi",
    }
)


def infer_bank_prefix(sender_hint: str | None, source_app_display_name: str | None = None) -> str | None:
    if sender_hint:
        upper = sender_hint.strip().upper()
        match = _DLT_SENDER_PREFIX.match(upper)
        body = match.group("body") if match else upper
        for token, label in _BANK_HINT_MAP:
            if token in body:
                return label
    if source_app_display_name:
        clean = source_app_display_name.strip()
        if clean:
            return clean
    return None


def _auto_account_id(normalized_key: str) -> str:
    return f"acct_{hashlib.sha256(normalized_key.encode('utf-8')).hexdigest()[:16]}"


def _infer_account_kind(
    account_reference: str | None,
    *,
    source_channel: str,
    sender_hint: str | None,
) -> AccountKind:
    if source_channel == "wallet_tap":
        return AccountKind.WALLET_PASS
    if account_reference is None or account_reference.startswith("app:"):
        return AccountKind.PAYMENT_APP
    if account_reference.startswith("wallet_pass:"):
        return AccountKind.WALLET_PASS
    if "@" in account_reference:
        return AccountKind.VPA
    if sender_hint and _CARD_SENDER_CUE.search(sender_hint):
        return AccountKind.CARD
    return AccountKind.BANK_ACCOUNT


def resolve_or_create_catalog_account(
    *,
    account_reference: str | None,
    catalog: Sequence[AccountCatalogEntry],
    source_channel: str = "sms",
    source_app_id: str | None = None,
    source_app_display_name: str | None = None,
    sender_hint: str | None = None,
    wallet_pass_name: str | None = None,
    allows_automatic_account_creation: bool = True,
    allows_source_app_account_fallback: bool = True,
) -> tuple[ExtractorAccountResolution, AccountCatalogEntry | None]:
    """Resolve an owned account or auto-create one when persistence-policy/2 permits."""

    if account_reference is not None and not account_reference.startswith("app:"):
        resolved = resolve_account(account_reference, tuple(catalog))
        if resolved.status in {ResolutionStatus.UNIQUELY_RESOLVED, ResolutionStatus.AMBIGUOUS}:
            return resolved, None
        if not allows_automatic_account_creation:
            return resolved, None
        normalized = normalize_account_alias(account_reference)
        if not normalized:
            return resolved, None
        kind = _infer_account_kind(
            account_reference, source_channel=source_channel, sender_hint=sender_hint
        )
        new_entry = AccountCatalogEntry(
            account_id=_auto_account_id(normalized),
            account_type=kind.value,
            aliases=(normalized,),
            owned=True,
        )
        alias_hash = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        return (
            ExtractorAccountResolution(
                ResolutionStatus.UNIQUELY_RESOLVED,
                1,
                account_id=new_entry.account_id,
                normalized_reference=normalized,
                matched_alias_hash=alias_hash,
            ),
            new_entry,
        )

    if wallet_pass_name and wallet_pass_name.strip():
        pass_key = f"wallet_pass:{' '.join(unicodedata.normalize('NFKC', wallet_pass_name).casefold().split())}"
        resolved = resolve_account(pass_key, tuple(catalog))
        if resolved.status in {ResolutionStatus.UNIQUELY_RESOLVED, ResolutionStatus.AMBIGUOUS}:
            return resolved, None
        if not allows_automatic_account_creation:
            return resolved, None
        new_entry = AccountCatalogEntry(
            account_id=_auto_account_id(pass_key),
            account_type=AccountKind.WALLET_PASS.value,
            aliases=(pass_key,),
            owned=True,
        )
        return (
            ExtractorAccountResolution(
                ResolutionStatus.UNIQUELY_RESOLVED,
                1,
                account_id=new_entry.account_id,
                normalized_reference=pass_key,
                matched_alias_hash=hashlib.sha256(pass_key.encode("utf-8")).hexdigest(),
            ),
            new_entry,
        )

    if allows_source_app_account_fallback and (source_app_id or source_app_display_name or account_reference):
        candidates: list[str] = []
        if source_app_id and source_app_id.strip():
            candidates.append(f"app:{' '.join(unicodedata.normalize('NFKC', source_app_id).casefold().split())}")
        if source_app_display_name and source_app_display_name.strip():
            candidates.append(
                f"app:{' '.join(unicodedata.normalize('NFKC', source_app_display_name).casefold().split())}"
            )
        if account_reference and account_reference.startswith("app:"):
            norm_ref = normalize_account_alias(account_reference)
            if norm_ref and norm_ref not in candidates:
                candidates.append(norm_ref)
        for alias_candidate in candidates:
            resolved = resolve_account(alias_candidate, tuple(catalog))
            if resolved.status in {ResolutionStatus.UNIQUELY_RESOLVED, ResolutionStatus.AMBIGUOUS}:
                return resolved, None
        if not allows_automatic_account_creation or not candidates:
            return ExtractorAccountResolution(ResolutionStatus.UNRESOLVED, 0), None
        primary_key = candidates[0]
        new_entry = AccountCatalogEntry(
            account_id=_auto_account_id(primary_key),
            account_type=AccountKind.PAYMENT_APP.value,
            aliases=tuple(dict.fromkeys(candidates)),
            owned=True,
        )
        return (
            ExtractorAccountResolution(
                ResolutionStatus.UNIQUELY_RESOLVED,
                1,
                account_id=new_entry.account_id,
                normalized_reference=primary_key,
                matched_alias_hash=hashlib.sha256(primary_key.encode("utf-8")).hexdigest(),
            ),
            new_entry,
        )

    return ExtractorAccountResolution(ResolutionStatus.MISSING, 0), None


def format_auto_account_display_name(
    *,
    account_reference: str | None,
    account_kind: AccountKind,
    sender_hint: str | None = None,
    source_app_display_name: str | None = None,
    wallet_pass_name: str | None = None,
) -> str:
    if account_kind == AccountKind.PAYMENT_APP:
        return (source_app_display_name or account_reference or "Payment App").removeprefix("app:").strip()
    if account_kind == AccountKind.WALLET_PASS:
        return (wallet_pass_name or account_reference or "Wallet Pass").removeprefix("wallet_pass:").strip()
    if account_kind == AccountKind.VPA and account_reference:
        return account_reference
    digits = "".join(ch for ch in (account_reference or "") if ch.isdecimal())
    suffix = digits[-4:] if len(digits) >= 4 else digits
    prefix = infer_bank_prefix(sender_hint, source_app_display_name)
    if prefix and suffix:
        return f"{prefix} ··{suffix}"
    if suffix:
        return f"Card ··{suffix}" if account_kind == AccountKind.CARD else f"Account ··{suffix}"
    return source_app_display_name or account_reference or "Account"


class StaleRevisionError(ValueError):
    """Raised when a late cross-source merge attempts to mutate a stale revision."""


@dataclass(frozen=True, slots=True)
class EmbeddedTimeCue:
    precision: Literal["datetime", "time_only", "date_only"]
    epoch_ms: int | None = None
    normalized_iso: str | None = None


@dataclass(frozen=True, slots=True)
class LinkedSourceEvidence:
    source_id: str
    source_channel: str
    source_app_key: str
    received_at_epoch_ms: int
    reference_ids: tuple[str, ...] = ()
    embedded_timestamps: tuple[EmbeddedTimeCue, ...] = ()
    raw_display_name: str | None = None


@dataclass(frozen=True, slots=True)
class IncomingAlertEvent:
    source_id: str
    idempotency_key: str
    source_channel: str
    source_app_key: str
    received_at_epoch_ms: int
    minor_units: int
    currency: str
    direction: str
    account_id: str | None
    account_kind: AccountKind | None
    account_display_name: str | None
    counterparty: str | None
    reference_ids: tuple[str, ...] = ()
    embedded_timestamps: tuple[EmbeddedTimeCue, ...] = ()
    tz_offset_minutes: int = 0


@dataclass(frozen=True, slots=True)
class ExistingTransaction:
    transaction_id: str
    revision_id: int
    event_epoch_ms: int
    minor_units: int
    currency: str
    direction: str
    account_id: str | None
    account_kind: AccountKind | None
    account_display_name: str | None
    counterparty: str | None
    is_edited: bool = False
    user_edited_fields: frozenset[str] = frozenset()
    linked_sources: tuple[LinkedSourceEvidence, ...] = ()
    reference_ids: tuple[str, ...] = ()
    embedded_timestamps: tuple[EmbeddedTimeCue, ...] = ()
    tombstoned_deleted: bool = False


class MergeAction(StrEnum):
    CREATE_NEW = "create_new"
    AUTO_MERGE = "auto_merge"
    REVIEW_SAME_SOURCE_DUPLICATE = "review_same_source_duplicate"
    REVIEW_DELAYED_CROSS_SOURCE = "review_delayed_cross_source"
    ALREADY_PERSISTED = "already_persisted"
    TOMBSTONED_DELETED = "tombstoned_deleted"


@dataclass(frozen=True, slots=True)
class MergeDecision:
    action: MergeAction
    signal: str
    target_transaction_id: str | None = None
    expected_revision_id: int | None = None
    merged_account_id: str | None = None
    merged_account_kind: AccountKind | None = None
    merged_account_display_name: str | None = None
    account_upgraded: bool = False
    merged_counterparty: str | None = None
    counterparty_enriched: bool = False
    preserved_user_edited_fields: tuple[str, ...] = ()
    reason_code: str = ""


def _connector_key(source_channel: str, source_app_key: str) -> tuple[str, str]:
    return (source_channel.strip().casefold(), source_app_key.strip().casefold())


def _accounts_compatible(
    existing: ExistingTransaction, incoming: IncomingAlertEvent
) -> bool:
    if existing.account_id is None or incoming.account_id is None:
        return True
    if existing.account_id == incoming.account_id:
        return True
    specific_kinds = {AccountKind.BANK_ACCOUNT, AccountKind.CARD, AccountKind.VPA}
    if existing.account_kind in specific_kinds and incoming.account_kind in specific_kinds:
        return False
    return True


def _counterparty_tokens(value: str | None) -> tuple[set[str], str]:
    if not value:
        return set(), ""
    normalized = unicodedata.normalize("NFKC", value).casefold()
    words = re.findall(r"[a-z0-9]+", normalized)
    filtered = [word for word in words if word not in _COUNTERPARTY_NOISE]
    effective = filtered if filtered else words
    compact = "".join(effective)
    return set(effective), compact


def counterparties_corroborate(left: str | None, right: str | None) -> bool:
    left_tokens, left_compact = _counterparty_tokens(left)
    right_tokens, right_compact = _counterparty_tokens(right)
    if not left_tokens or not right_tokens:
        return False
    shared = left_tokens & right_tokens
    if any(len(token) >= 3 for token in shared):
        return True
    if len(left_compact) >= 4 and len(right_compact) >= 4:
        if left_compact in right_compact or right_compact in left_compact:
            return True
    return False


def _embedded_time_matches(
    cue: EmbeddedTimeCue,
    target_epoch_ms: int,
    *,
    tolerance_ms: int,
    tz_offset_minutes: int = 0,
) -> bool:
    if cue.precision == "datetime" and cue.epoch_ms is not None:
        return abs(cue.epoch_ms - target_epoch_ms) <= tolerance_ms
    if cue.precision == "time_only" and cue.normalized_iso:
        parts = cue.normalized_iso.split(":")
        if len(parts) < 2:
            return False
        hour = int(parts[0])
        minute = int(parts[1])
        second = int(parts[2]) if len(parts) >= 3 else 0
        tz = timezone(timedelta(minutes=tz_offset_minutes))
        target_dt = datetime.fromtimestamp(target_epoch_ms / 1000.0, tz=timezone.utc).astimezone(tz)
        for day_delta in (-1, 0, 1):
            candidate_dt = (target_dt + timedelta(days=day_delta)).replace(
                hour=hour, minute=minute, second=second, microsecond=0
            )
            candidate_ms = int(candidate_dt.timestamp() * 1000)
            if abs(candidate_ms - target_epoch_ms) <= tolerance_ms:
                return True
    return False


def _merge_fields(
    existing: ExistingTransaction, incoming: IncomingAlertEvent
) -> tuple[str | None, AccountKind | None, str | None, bool, str | None, bool, tuple[str, ...]]:
    locked_fields = set(existing.user_edited_fields)
    if existing.is_edited and not locked_fields:
        locked_fields = {"account", "counterparty"}

    preserved: list[str] = []
    merged_account_id = existing.account_id
    merged_account_kind = existing.account_kind
    merged_account_name = existing.account_display_name
    account_upgraded = False

    if "account" in locked_fields:
        preserved.append("account")
    elif incoming.account_id is not None and should_upgrade_account(
        existing.account_kind, incoming.account_kind
    ):
        merged_account_id = incoming.account_id
        merged_account_kind = incoming.account_kind
        merged_account_name = incoming.account_display_name
        account_upgraded = True

    merged_counterparty = existing.counterparty
    counterparty_enriched = False
    if "counterparty" in locked_fields:
        preserved.append("counterparty")
    elif not existing.counterparty and incoming.counterparty:
        merged_counterparty = incoming.counterparty
        counterparty_enriched = True

    return (
        merged_account_id,
        merged_account_kind,
        merged_account_name,
        account_upgraded,
        merged_counterparty,
        counterparty_enriched,
        tuple(sorted(preserved)),
    )


class CrossSourceMerger:
    """Pure 4-signal variable-delay cross-source deduplicator and merger."""

    def __init__(
        self,
        *,
        same_source_duplicate_window_ms: int = 300_000,
        cross_source_tight_window_ms: int = 300_000,
        cross_source_extended_window_ms: int = 86_400_000,
        cross_source_ambiguous_review_window_ms: int = 21_600_000,
        cross_source_utr_window_ms: int = 604_800_000,
        cross_source_embedded_time_tolerance_ms: int = 300_000,
        cross_source_embedded_time_max_lag_ms: int = 172_800_000,
    ) -> None:
        self.same_source_duplicate_window_ms = same_source_duplicate_window_ms
        self.cross_source_tight_window_ms = cross_source_tight_window_ms
        self.cross_source_extended_window_ms = cross_source_extended_window_ms
        self.cross_source_ambiguous_review_window_ms = cross_source_ambiguous_review_window_ms
        self.cross_source_utr_window_ms = cross_source_utr_window_ms
        self.cross_source_embedded_time_tolerance_ms = cross_source_embedded_time_tolerance_ms
        self.cross_source_embedded_time_max_lag_ms = cross_source_embedded_time_max_lag_ms

    def evaluate(
        self,
        incoming: IncomingAlertEvent,
        existing_transactions: Sequence[ExistingTransaction],
        *,
        persisted_source_ids: frozenset[str] = frozenset(),
        persisted_idempotency_keys: frozenset[str] = frozenset(),
        deleted_source_ids: frozenset[str] = frozenset(),
    ) -> MergeDecision:
        if incoming.source_id in deleted_source_ids:
            return MergeDecision(
                action=MergeAction.TOMBSTONED_DELETED,
                signal="deleted_linked_source_tombstone",
                reason_code="duplicate_tombstoned_deleted",
            )
        if (
            incoming.source_id in persisted_source_ids
            or incoming.idempotency_key in persisted_idempotency_keys
        ):
            return MergeDecision(
                action=MergeAction.ALREADY_PERSISTED,
                signal="idempotency_or_source_key",
                reason_code="duplicate_already_persisted",
            )

        incoming_connector = _connector_key(incoming.source_channel, incoming.source_app_key)
        incoming_refs = {ref.strip().upper() for ref in incoming.reference_ids if ref.strip()}

        # Check deleted merged transactions in candidate records as well.
        for candidate in existing_transactions:
            if candidate.tombstoned_deleted and any(
                link.source_id == incoming.source_id for link in candidate.linked_sources
            ):
                return MergeDecision(
                    action=MergeAction.TOMBSTONED_DELETED,
                    signal="deleted_linked_source_tombstone",
                    target_transaction_id=candidate.transaction_id,
                    reason_code="duplicate_tombstoned_deleted",
                )

        matching = [
            tx
            for tx in existing_transactions
            if not tx.tombstoned_deleted
            and tx.minor_units == incoming.minor_units
            and tx.currency == incoming.currency
            and tx.direction == incoming.direction
        ]

        # 1. Same-source check: identical channel + connector within 5 min -> Review (never silent drop).
        for candidate in matching:
            candidate_connectors = {
                _connector_key(link.source_channel, link.source_app_key)
                for link in candidate.linked_sources
            }
            if incoming_connector not in candidate_connectors:
                continue
            candidate_refs = {
                ref.strip().upper() for ref in candidate.reference_ids if ref.strip()
            }
            if incoming_refs and candidate_refs and incoming_refs.isdisjoint(candidate_refs):
                continue
            if (
                abs(incoming.received_at_epoch_ms - candidate.event_epoch_ms)
                <= self.same_source_duplicate_window_ms
                and _accounts_compatible(candidate, incoming)
            ):
                return MergeDecision(
                    action=MergeAction.REVIEW_SAME_SOURCE_DUPLICATE,
                    signal="same_source_duplicate_window",
                    target_transaction_id=candidate.transaction_id,
                    expected_revision_id=candidate.revision_id,
                    reason_code="duplicate_possible",
                )

        # 2. Cross-channel evaluation on candidates with an open slot for incoming_connector.
        cross_candidates = [
            tx
            for tx in matching
            if incoming_connector
            not in {
                _connector_key(link.source_channel, link.source_app_key)
                for link in tx.linked_sources
            }
            and _accounts_compatible(tx, incoming)
        ]

        best_delayed_review: ExistingTransaction | None = None
        for candidate in sorted(
            cross_candidates,
            key=lambda tx: abs(incoming.received_at_epoch_ms - tx.event_epoch_ms),
        ):
            gap_ms = abs(incoming.received_at_epoch_ms - candidate.event_epoch_ms)
            candidate_refs = {
                ref.strip().upper() for ref in candidate.reference_ids if ref.strip()
            }

            # Signal 1: Reference ID / 12-digit UTR match (up to 7 days).
            if incoming_refs and candidate_refs:
                if not incoming_refs.isdisjoint(candidate_refs):
                    if gap_ms <= self.cross_source_utr_window_ms:
                        return self._build_auto_merge(candidate, incoming, "signal_1_utr_match")
                    continue
                # Conflicting explicit UTR/Ref IDs -> distinct transactions.
                continue

            # Signal 2: Embedded event timestamp in delayed alert text (up to 48h delivery lag).
            if gap_ms <= self.cross_source_embedded_time_max_lag_ms:
                if any(
                    _embedded_time_matches(
                        cue,
                        candidate.event_epoch_ms,
                        tolerance_ms=self.cross_source_embedded_time_tolerance_ms,
                        tz_offset_minutes=incoming.tz_offset_minutes,
                    )
                    for cue in incoming.embedded_timestamps
                ) or any(
                    _embedded_time_matches(
                        cue,
                        incoming.received_at_epoch_ms,
                        tolerance_ms=self.cross_source_embedded_time_tolerance_ms,
                        tz_offset_minutes=incoming.tz_offset_minutes,
                    )
                    for cue in candidate.embedded_timestamps
                ):
                    return self._build_auto_merge(candidate, incoming, "signal_2_embedded_timestamp")

            # Signal 3: Tight delivery window (<= 5 min) & compatible account.
            if gap_ms <= self.cross_source_tight_window_ms:
                return self._build_auto_merge(candidate, incoming, "signal_3_tight_window")

            # Signal 4a: Extended window (5 min - 24h) with matching counterparty tokens.
            if gap_ms <= self.cross_source_extended_window_ms and counterparties_corroborate(
                candidate.counterparty, incoming.counterparty
            ):
                return self._build_auto_merge(
                    candidate, incoming, "signal_4a_counterparty_corroborated"
                )

            # Signal 4b: Ambiguous delayed cross-source match (5 min - 6h, counterparty missing/differs).
            if (
                gap_ms <= self.cross_source_ambiguous_review_window_ms
                and best_delayed_review is None
            ):
                best_delayed_review = candidate

        if best_delayed_review is not None:
            return MergeDecision(
                action=MergeAction.REVIEW_DELAYED_CROSS_SOURCE,
                signal="signal_4b_ambiguous_delayed",
                target_transaction_id=best_delayed_review.transaction_id,
                expected_revision_id=best_delayed_review.revision_id,
                reason_code="duplicate_possible_delayed",
            )

        return MergeDecision(
            action=MergeAction.CREATE_NEW,
            signal="distinct_new_transaction",
            merged_account_id=incoming.account_id,
            merged_account_kind=incoming.account_kind,
            merged_account_display_name=incoming.account_display_name,
            merged_counterparty=incoming.counterparty,
            reason_code="extractor_posted_valid",
        )

    @staticmethod
    def _build_auto_merge(
        candidate: ExistingTransaction, incoming: IncomingAlertEvent, signal: str
    ) -> MergeDecision:
        (
            acct_id,
            acct_kind,
            acct_name,
            acct_upgraded,
            counterparty,
            cp_enriched,
            preserved,
        ) = _merge_fields(candidate, incoming)
        return MergeDecision(
            action=MergeAction.AUTO_MERGE,
            signal=signal,
            target_transaction_id=candidate.transaction_id,
            expected_revision_id=candidate.revision_id,
            merged_account_id=acct_id,
            merged_account_kind=acct_kind,
            merged_account_display_name=acct_name,
            account_upgraded=acct_upgraded,
            merged_counterparty=counterparty,
            counterparty_enriched=cp_enriched,
            preserved_user_edited_fields=preserved,
            reason_code="cross_source_merged",
        )


def apply_merge(
    existing: ExistingTransaction,
    incoming: IncomingAlertEvent,
    decision: MergeDecision,
    *,
    expected_revision_id: int | None = None,
) -> ExistingTransaction:
    """Apply a confirmed or automatic cross-source merge with optimistic revision protection."""

    if expected_revision_id is not None and existing.revision_id != expected_revision_id:
        raise StaleRevisionError(
            f"expected revision {expected_revision_id}, found {existing.revision_id}"
        )
    if decision.expected_revision_id is not None and existing.revision_id != decision.expected_revision_id:
        raise StaleRevisionError(
            f"decision expected revision {decision.expected_revision_id}, found {existing.revision_id}"
        )
    (
        acct_id,
        acct_kind,
        acct_name,
        _acct_upgraded,
        counterparty,
        _cp_enriched,
        _preserved,
    ) = _merge_fields(existing, incoming)
    new_link = LinkedSourceEvidence(
        source_id=incoming.source_id,
        source_channel=incoming.source_channel,
        source_app_key=incoming.source_app_key,
        received_at_epoch_ms=incoming.received_at_epoch_ms,
        reference_ids=incoming.reference_ids,
        embedded_timestamps=incoming.embedded_timestamps,
    )
    merged_refs = tuple(dict.fromkeys((*existing.reference_ids, *incoming.reference_ids)))
    merged_times = tuple((*existing.embedded_timestamps, *incoming.embedded_timestamps))
    return ExistingTransaction(
        transaction_id=existing.transaction_id,
        revision_id=existing.revision_id + 1,
        event_epoch_ms=existing.event_epoch_ms,
        minor_units=existing.minor_units,
        currency=existing.currency,
        direction=existing.direction,
        account_id=acct_id,
        account_kind=acct_kind,
        account_display_name=acct_name,
        counterparty=counterparty,
        is_edited=existing.is_edited,
        user_edited_fields=existing.user_edited_fields,
        linked_sources=(*existing.linked_sources, new_link),
        reference_ids=merged_refs,
        embedded_timestamps=merged_times,
        tombstoned_deleted=existing.tombstoned_deleted,
    )
