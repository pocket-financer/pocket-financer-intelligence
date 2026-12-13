"""Currency configuration and exact-money parsing."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from decimal import Decimal, DecimalException, InvalidOperation, localcontext

from .types import CurrencyProvenance


MAX_SIGNED_64 = (1 << 63) - 1

ISO_MINOR_UNITS: dict[str, int] = {
    "AED": 2,
    "AUD": 2,
    "BRL": 2,
    "CAD": 2,
    "CHF": 2,
    "CNY": 2,
    "CZK": 2,
    "DKK": 2,
    "EUR": 2,
    "GBP": 2,
    "HKD": 2,
    "HUF": 2,
    "IDR": 2,
    "ILS": 2,
    "INR": 2,
    "JPY": 0,
    "KRW": 0,
    "MXN": 2,
    "MYR": 2,
    "NOK": 2,
    "NZD": 2,
    "PHP": 2,
    "PLN": 2,
    "RON": 2,
    "SAR": 2,
    "SEK": 2,
    "SGD": 2,
    "THB": 2,
    "TRY": 2,
    "TWD": 2,
    "USD": 2,
    "VND": 0,
    "ZAR": 2,
}

# ISO 4217 List One current currencies and funds, checked against the official
# SIX Maintenance Agency XML on 2026-09-01. This set distinguishes a real but
# unsupported currency code from arbitrary three-letter SMS tokens such as UPI.
ISO_4217_CURRENT_CODES = frozenset(
    """
    AED AFN ALL AMD AOA ARS AUD AWG AZN BAM BBD BDT BHD BIF BMD BND BOB BOV BRL
    BSD BTN BWP BYN BZD CAD CDF CHE CHF CHW CLF CLP CNY COP COU CRC CUP CVE CZK
    DJF DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD GNF GTQ GYD HKD
    HNL HTG HUF IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW KWD
    KYD KZT LAK LBP LKR LRD LSL LYD MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK
    MXN MXV MYR MZN NAD NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG QAR
    RON RSD RUB RWF SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP STN SVC SYP SZL
    THB TJS TMT TND TOP TRY TTD TWD TZS UAH UGX USD USN UYI UYU UYW UZS VED VES
    VND VUV WST XAD XAF XAG XAU XBA XBB XBC XBD XCD XCG XDR XOF XPD XPF XPT
    XSU XTS XUA XXX YER ZAR ZMW ZWG
    """.split()
)

_EU_DOT_GROUP_COMMA_DEC = re.compile(r"^\d{1,3}(?:\.\d{3})+,\d+$")
_COMMA_GROUP_DOT_DEC = re.compile(r"^(?:\d{1,3}(?:,\d{3})+|\d{1,3}(?:,\d{2})+,\d{3})\.\d+$")
_COMMA_GROUP_INT = re.compile(r"^(?:\d{1,3}(?:,\d{3})+|\d{1,3}(?:,\d{2})+,\d{3})$")
_COMMA_DECIMAL = re.compile(r"^\d+,\d{1,2}$")
_SPACE_GROUPED = re.compile(r"^\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?:[.,]\d+)?$")


@dataclass(frozen=True, slots=True)
class CurrencyContext:
    primary_currency: str
    profile_ids: tuple[str, ...] = ("core-en",)

    def __post_init__(self) -> None:
        code = self.primary_currency.upper()
        if code not in ISO_MINOR_UNITS:
            raise ValueError("primary currency is not in the supported ISO-4217 table")
        object.__setattr__(self, "primary_currency", code)

    @property
    def config_hash(self) -> str:
        # Import locally to keep profile declarations independent from money
        # parsing while binding each operation to executable profile revisions.
        from .profiles import resolve_profiles

        profiles = resolve_profiles(self.profile_ids)
        canonical = json.dumps(
            {
                "primary_currency": self.primary_currency,
                "profiles": [
                    {"profile_id": profile.profile_id, "revision": profile.revision}
                    for profile in profiles
                ],
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ParsedMoney:
    minor_units: int
    currency: str
    provenance: CurrencyProvenance


def normalize_money_number_text(number_text: str) -> str:
    """Normalize dot-decimal, lakh/western comma grouping, and European comma-decimal text."""
    stripped = number_text.strip()
    if not stripped:
        raise ValueError("amount is not valid decimal money")
    if any(ws in stripped for ws in (" ", "\u00a0", "\u202f")):
        if not _SPACE_GROUPED.fullmatch(stripped):
            raise ValueError("amount is not valid decimal money")
        stripped = stripped.replace(" ", "").replace("\u00a0", "").replace("\u202f", "")
    if "," in stripped and "." in stripped:
        if _EU_DOT_GROUP_COMMA_DEC.fullmatch(stripped):
            return stripped.replace(".", "").replace(",", ".")
        if _COMMA_GROUP_DOT_DEC.fullmatch(stripped):
            return stripped.replace(",", "")
        raise ValueError("amount is not valid decimal money")
    if "," in stripped:
        if _COMMA_GROUP_INT.fullmatch(stripped):
            return stripped.replace(",", "")
        if _COMMA_DECIMAL.fullmatch(stripped):
            return stripped.replace(",", ".")
        raise ValueError("amount is not valid decimal money")
    return stripped


def parse_money(
    number_text: str,
    *,
    currency: str,
    provenance: CurrencyProvenance,
) -> ParsedMoney:
    currency = currency.upper()
    if currency not in ISO_MINOR_UNITS:
        raise ValueError("amount currency is unsupported")
    normalized = normalize_money_number_text(number_text)
    try:
        value = Decimal(normalized)
    except InvalidOperation as exc:
        raise ValueError("amount is not valid decimal money") from exc
    if not value.is_finite() or value <= 0:
        raise ValueError("amount must be finite and greater than zero")
    scale = ISO_MINOR_UNITS[currency]
    if "." in normalized:
        _, fraction = normalized.split(".", 1)
        if len(fraction) > scale:
            raise ValueError("amount has more precision than its currency permits")
    try:
        # Money is bounded before quantization, so an oversized untrusted number
        # cannot overflow Decimal's precision and escape the validation boundary.
        # Use an isolated context: caller precision must never round valid money.
        with localcontext() as context:
            context.prec = 64
            quantum = Decimal(1).scaleb(-scale)
            if value > Decimal(MAX_SIGNED_64).scaleb(-scale):
                raise ValueError("amount exceeds signed 64-bit minor units")
            if value.quantize(quantum) != value:
                raise ValueError("amount has more precision than its currency permits")
            minor_units = int(value * (10**scale))
    except DecimalException as exc:
        raise ValueError("amount is not valid decimal money") from exc
    return ParsedMoney(minor_units, currency, provenance)
