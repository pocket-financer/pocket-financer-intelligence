"""Pure, deterministic, strictly fail-open alert prefilter (pocketfinancer.alert-prefilter/2).

No storage, network, model runtime, or sender dependency: takes only an immutable
SMS or canonical notification body and excludes unambiguously non-transactional
messages before inference. Any uncertainty or completed-transaction cue always
passes through to the SLM.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal


POLICY_ID = "pocketfinancer.alert-prefilter/2"

_FLAGS = re.IGNORECASE | re.DOTALL

_HAS_DIGIT = re.compile(r"\d")

_LEADING_APP_HEADER = re.compile(r"^\[[^\]\r\n]{1,64}\][ \t]*\r?\n+")

_OS_SENSITIVE_REDACTED = re.compile(
    r"^(?:sensitive\s+(?:notification\s+)?content\s+hidden|"
    r"notification\s+content\s+hidden|"
    r"contents?\s+hidden)"
    r"(?:\s*\(\d+\s+(?:messages?|notifications?)\))?\.?$",
    _FLAGS,
)

_NOTIFICATION_GROUP_SUMMARY = re.compile(
    r"^(?:you\s+have\s+)?\d{1,4}\s+(?:new\s+|unread\s+)?"
    r"(?:notifications?|messages?|alerts?|emails?|updates?)"
    r"(?:\s+from\s+\d+\s+(?:chats?|conversations?|senders?))?\.?$",
    _FLAGS,
)

# Future/conditional/negated clauses (for example, "Once approved, money will
# be debited") must not count as completed movement inside the guard.
_FUTURE_OR_CONDITIONAL = re.compile(
    r"(?:"
    r"\b(?:once\s+approved|on\s+approving\s+the\s+request)\b[^.!?\n]*|"
    r"\b(?:will|shall|may|might|would|should|scheduled\s+to|set\s+to|about\s+to|going\s+to|yet\s+to|not(?:\s+been)?)\s+"
    r"(?:be\s+)?(?:debited|credited|spent|deducted|withdrawn|deposited|transferred|refunded|reversed|charged|paid|purchased)\b"
    r")",
    _FLAGS,
)

_ISO_CODES = (
    r"aed|aud|brl|cad|chf|cny|czk|dkk|eur|gbp|hkd|huf|idr|ils|inr|jpy|krw|"
    r"mxn|myr|nok|nzd|php|pln|ron|sar|sek|sgd|thb|try|twd|usd|vnd|zar"
)
_CURRENCY_MARKER = (
    rf"(?:(?<![a-z])(?:rs\.?|{_ISO_CODES})(?![a-z])|"
    r"(?<![a-z])(?:s|a|au|c|ca|hk|nz|r|nt)?\$|"
    r"(?<![a-z])(?:fr\.?|rm|kr)(?=\s*\d)|"
    r"₹|€|£|¥|₪|₩|₱|฿|₺|₫|zł)"
)

# Never exclude via OTP, collect-request, or telecom rules if a completed
# movement phrase appears (for example, "Rs. 500 without OTP/PIN at MERCHANT").
_COMPLETED_GUARD = re.compile(
    r"(?:"
    r"\b(?:debited|credited|spent|deducted|withdrawn|deposited|transferred|refunded|reversed|"
    r"paid|charged|purchased|"
    r"autopaid|auto-?debited|money\s+transfer|"
    r"has\s+been\s+received|received\s+towards|without\s+otp)\b|"
    rf"\b(?:sent|txn)\s+{_CURRENCY_MARKER}|"
    rf"\bpayment\s+of\s+{_CURRENCY_MARKER}.*\b(?:successful|received|completed)\b|"
    rf"\btransaction\s+of\s+{_CURRENCY_MARKER}.*\b(?:successful|completed)\b"
    r")",
    _FLAGS,
)

_GAMING_PROMO = re.compile(
    r"\b(?:rummy|my11circle|dream11|junglee\s*rummy|mpl\s*pro|winzo)\b",
    _FLAGS,
)

_GAMING_SPAM_CUE = re.compile(
    r"\b(?:bonus|win(?:ning)?|download|play|free|claim|offer|prize|jackpot)\b",
    _FLAGS,
)

_DEBIT_COMPLETED = re.compile(
    r"\b(?:debited|spent|deducted|withdrawn|paid|charged|purchased|autopaid|auto-?debited)\b",
    _FLAGS,
)

_COLLECT_OR_MANDATE_REQUEST = re.compile(
    r"(?:"
    rf"\bhas\s+requested\s+(?:{_CURRENCY_MARKER}|\bmoney\b)|"
    rf"\brequested\s+(?:{_CURRENCY_MARKER}\s*[\d.,]+|[\d.,]+\s*{_CURRENCY_MARKER})\s+from\s+you\b|"
    rf"\bpayment\s+request\s+(?:of|for)\s+{_CURRENCY_MARKER}|"
    r"\bonce\s+approved,?\s*(?:money|the\s+amount)\s+will\s+be\s+debited\b|"
    r"\bon\s+approving\s+the\s+request\b|"
    r"\bupi[- ]mandate\s+request\b|"
    r"\bcollect\s+request\b"
    r")",
    _FLAGS,
)

_OTP_SAME_SENTENCE_160 = r"(?:\.(?!\s+[a-z])|[^.!?]){0,160}?"
_OTP_SAME_SENTENCE_80 = r"(?:\.(?!\s+[a-z])|[^.!?]){0,80}?"
_OTP_KEYWORD = (
    r"\b(?:otp|one[- ]time[- ]password|verification\s+code|security\s+code|"
    r"login\s+code|auth(?:entication)?\s+code)\b"
)

_OTP_VERIFICATION = re.compile(
    r"(?:"
    rf"{_OTP_KEYWORD}{_OTP_SAME_SENTENCE_160}(?:\b(?:is|for)\b|:){_OTP_SAME_SENTENCE_80}\b\d{{4,8}}\b|"
    rf"{_OTP_KEYWORD}{_OTP_SAME_SENTENCE_80}\b\d{{4,8}}\b{_OTP_SAME_SENTENCE_80}(?:\b(?:is|for)\b|:)|"
    r"\b\d{4,8}\b\s+is\s+(?:(?:your|the)\s+)?(?:otp|one[- ]time[- ]password|"
    r"verification\s+code|security\s+code|secret\s+code|pin|mpin)\b|"
    r"\botp\s*(?:is|:|-)\s*\d{4,8}\b|"
    r"\buse\s+(?:otp\s*)?\d{4,8}\s+(?:as|to)\b"
    r")",
    _FLAGS,
)

_TELECOM_NOTICE = re.compile(
    r"(?:"
    r"\bdaily\s+data\s+quota\s+used\b|"
    r"\bhigh[- ]speed\s+data\b|"
    r"\bplan\s+has\s+expired\b|"
    r"प्लॅन\s+(?:समाप्त|लवकरच)|"
    r"कॉलरट्यून्स|"
    r"\bvi\s+super\s+hour\b|"
    r"\bvi\s+exclusive\b|"
    r"\bbinge\s+all\s+night\b|"
    r"\bcaller\s*tune\b|"
    r"\bmissed\s+call\s+alert\b|"
    r"\brecharge\s+(?:now|today|with\s+rs|your\s+(?:jio|vi|airtel))\b|"
    r"\bunlimited\s+pack\b.*\bexpir"
    r")",
    _FLAGS,
)

_BROKERAGE_EOD_REPORT = re.compile(
    r"(?:"
    r"\breported\s+your\s+fund\s+bal(?:ance)?\b|"
    r"\byour\s+traded\s+value\s+for\b.*national\s+stock\s+exchange|"
    r"\btotal\s+amount\s+payable\s+to\s+you\s+at\s+the\s+end\s+of\s+date\b"
    r")",
    _FLAGS,
)

_FINANCIAL_CUE = re.compile(
    r"(?:"
    rf"(?<![a-z])(?:rs\.?|{_ISO_CODES})(?![a-z])|"
    r"(?<![a-z])(?:rm|fr\.)(?=\s*\d)|"
    r"(?<![a-z])kr(?=\s*\d)|"
    r"\brupees?\b|₹|\$|€|£|¥|₪|₩|₱|฿|₺|₫|zł|"
    r"\b(?:bank|a/c|acct|account|card|visa|mastercard|amex|discover|rupay|"
    r"upi|vpa|neft|imps|rtgs|nach|sepa|ach|wire|wallet|"
    r"paytm|phonepe|gpay|google\s*pay|apple\s*pay|samsung\s*(?:pay|wallet)|"
    r"monzo|revolut|wise|venmo|zelle|cash\s*app|paypal|simpl|slice|onecard|cred|apay|amazon\s*pay|"
    r"debited|credited|spent|paid|charged|purchase|purchased|deducted|withdrawn|deposited|transferred|"
    r"received|refund|reversed|txn|transaction|payment|bill|emi|mandate|"
    r"autopay|balance|salary|dividend|sip|redemption|payout|top[- ]?up)\b"
    r")",
    _FLAGS,
)


@dataclass(frozen=True, slots=True)
class PrefilterResult:
    decision: Literal["pass", "exclude"]
    reason: str


def _payload_without_app_header(body: str) -> str:
    stripped = body.strip()
    without_header = _LEADING_APP_HEADER.sub("", stripped, count=1).strip()
    return without_header


def prefilter(body: str) -> PrefilterResult:
    """Classify an immutable alert body; ``pass`` means send to the local SLM."""
    if not body or not body.strip():
        return PrefilterResult("exclude", "empty")

    payload = _payload_without_app_header(body)
    payload_lines = [line.strip() for line in payload.splitlines() if line.strip()]
    if any(_OS_SENSITIVE_REDACTED.fullmatch(line) for line in payload_lines) and not _COMPLETED_GUARD.search(
        _FUTURE_OR_CONDITIONAL.sub(" ", payload)
    ):
        return PrefilterResult("exclude", "os_sensitive_redacted")

    if not _HAS_DIGIT.search(body):
        return PrefilterResult("exclude", "no_digits")

    sanitized = _FUTURE_OR_CONDITIONAL.sub(" ", body)
    has_completed = bool(_COMPLETED_GUARD.search(sanitized))

    if not has_completed and (
        _NOTIFICATION_GROUP_SUMMARY.fullmatch(payload)
        or (len(payload_lines) >= 2 and _NOTIFICATION_GROUP_SUMMARY.fullmatch(payload_lines[-1]) and not _CURRENCY_MARKER_PRESENT(payload))
    ):
        return PrefilterResult("exclude", "notification_group_summary")

    if _GAMING_PROMO.search(body) and (
        not has_completed
        or (_GAMING_SPAM_CUE.search(body) and not _DEBIT_COMPLETED.search(sanitized))
    ):
        return PrefilterResult("exclude", "gaming_promo")
    if not has_completed and _COLLECT_OR_MANDATE_REQUEST.search(body):
        return PrefilterResult("exclude", "collect_or_mandate_request")
    if not has_completed and _OTP_VERIFICATION.search(body):
        return PrefilterResult("exclude", "otp_verification")
    if not has_completed and _TELECOM_NOTICE.search(body):
        return PrefilterResult("exclude", "telecom_notice")
    if _BROKERAGE_EOD_REPORT.search(body):
        return PrefilterResult("exclude", "brokerage_eod_report")
    if not _FINANCIAL_CUE.search(body):
        return PrefilterResult("exclude", "no_financial_cue")
    return PrefilterResult("pass", "eligible")


_CURRENCY_MARKER_RE = re.compile(_CURRENCY_MARKER, _FLAGS)


def _CURRENCY_MARKER_PRESENT(text: str) -> bool:
    return bool(_CURRENCY_MARKER_RE.search(text))
