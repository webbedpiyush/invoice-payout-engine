"""Core data types. Money is always Decimal; floats never touch an amount."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any


class Decision(str, Enum):
    AUTO_APPROVE = "AUTO_APPROVE"
    ESCALATE_TO_HUMAN = "ESCALATE_TO_HUMAN"
    REJECT = "REJECT"


class Severity(str, Enum):
    REJECT = "reject"
    ESCALATE = "escalate"


DOC_INVOICE = "invoice"
DOC_NOT_INVOICE = "not_invoice"
DOC_UNKNOWN = "unknown"


@dataclass
class Document:
    """One unit of work: an email, an OCR dump, or one invoice from a CSV."""

    doc_id: str
    source_file: str
    sha256: str
    kind: str  # email | ocr | csv | unknown
    text: str
    structured: dict[str, Any] | None = None  # set only for CSV rows
    load_error: str | None = None


@dataclass
class LineItem:
    description: str | None = None
    qty: Decimal | None = None
    unit_price: Decimal | None = None
    amount: Decimal | None = None
    sku: str | None = None
    quote: str | None = None
    derived: list[str] = field(default_factory=list)  # values computed, not read


# Fields the grounding step checks against the source text.
SCALAR_FIELDS = (
    "invoice_number",
    "vendor_name",
    "gstin",
    "po_number",
    "currency",
    "subtotal",
    "gst",
    "grand_total",
    "bank_account",
    "ifsc",
    "sender_email",
)
MONEY_FIELDS = ("subtotal", "gst", "grand_total")


@dataclass
class Extraction:
    doc_type: str = DOC_UNKNOWN
    invoice_number: str | None = None
    vendor_name: str | None = None
    gstin: str | None = None
    po_number: str | None = None
    currency: str | None = None
    subtotal: Decimal | None = None
    gst: Decimal | None = None
    grand_total: Decimal | None = None
    bank_account: str | None = None
    ifsc: str | None = None
    sender_email: str | None = None
    line_items: list[LineItem] = field(default_factory=list)
    evidence: dict[str, str] = field(default_factory=dict)  # field -> source quote
    extractor: str = "none"
    model: str | None = None
    ungrounded: list[str] = field(default_factory=list)
    ambiguous: list[str] = field(default_factory=list)  # fields with conflicting values
    disagreements: list[str] = field(default_factory=list)  # LLM vs offline extractor
    error: str | None = None


@dataclass
class Check:
    name: str
    passed: bool
    severity: Severity
    reason_code: str | None = None
    evidence: str = ""


@dataclass
class DecisionRecord:
    document_id: str
    source_file: str
    source_sha256: str
    doc_type: str
    decision: Decision
    reason_codes: list[str]
    checks: list[Check]
    extraction: Extraction
    vendor_id: str | None = None
    po_number: str | None = None
    payable_amount: Decimal | None = None
    idempotency_key: str | None = None
    ledger_action: str = "none"  # none | inserted | already_in_ledger

    def to_dict(self) -> dict[str, Any]:
        return to_jsonable(asdict(self))


# ---------------------------------------------------------------- helpers

_AMOUNT_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
# Western 1,234,567 or Indian 12,34,567: groups of 2-3 digits, the last one exactly 3.
_GROUPED_RE = re.compile(r"^-?\d{1,3}(?:,\d{2,3})*,\d{3}(?:\.\d+)?$")


def parse_amount(raw: Any) -> Decimal | None:
    """'Rs 16,000' / '65,000' / 450.00 / 26560 -> Decimal. Anything unclear -> None."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, Decimal)):
        return Decimal(raw)
    if isinstance(raw, float):
        return Decimal(str(raw))
    s = str(raw).strip()
    s = re.sub(r"(?i)^(rs\.?|inr|usd|₹)\s*", "", s)
    s = re.sub(r"(?i)\s*(inr|usd)$", "", s)
    s = s.replace(" ", "")
    if "," in s and not _GROUPED_RE.match(s):
        return None  # "11,8" is a fragment, not eleven-point-eight or 118
    s = s.replace(",", "")
    if not _AMOUNT_RE.match(s):
        return None
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def norm_invoice_no(raw: str | None) -> str | None:
    if not raw:
        return None
    n = re.sub(r"[^A-Z0-9]", "", raw.upper())
    return n or None


def norm_name(raw: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (raw or "").lower()).strip()


def to_jsonable(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        # integral amounts print as ints, others keep their precision
        return int(obj) if obj == obj.to_integral_value() else str(obj)
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, dict):
        return {k: to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_jsonable(v) for v in obj]
    return obj
