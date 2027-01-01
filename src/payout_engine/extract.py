"""Extraction: text -> fixed schema, plus the grounding check.

OfflineExtractor is deterministic (regex) and is the default. It is also the
cross-check when the Claude extractor runs (see llm.py). Whatever extractor
produced the fields, `ground()` drops every value that cannot be found in the
source text before any rule sees it.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Protocol

from .models import (
    DOC_INVOICE,
    DOC_NOT_INVOICE,
    DOC_UNKNOWN,
    MONEY_FIELDS,
    SCALAR_FIELDS,
    Document,
    Extraction,
    LineItem,
    parse_amount,
)


class Extractor(Protocol):
    name: str

    def extract(self, doc: Document) -> Extraction: ...


CUR = r"(?:Rs\.?|INR|USD|₹)"
# Atomic: a number is read whole or not at all. "11,8??" must not shrink to "11".
NUM = r"((?>\d(?:[\d,]*\d)?(?:\.\d+)?))(?![\d%?#*\w])"
SKU = r"[A-Z0-9]+(?:-[A-Z0-9]+)+"

NOT_INVOICE_MARKERS = re.compile(
    r"(?i)not\s+a\s+tax\s+invoice|delivery\s+challan|packing\s+slip|do\s+not\s+remit"
)
INVOICE_WORD = re.compile(r"(?i)\binv(?:oice)?\b")

RE_FROM = re.compile(r"(?im)^From:[ \t]*.*?([\w.+-]+@[\w-]+(?:\.[\w-]+)+)")
RE_INVOICE_NO = re.compile(
    r"(?:(?i:invoice)(?:[ \t]*(?i:no\.?|number|#))?|(?i:inv)[ \t]*#)[ \t]*[:#]?[ \t]*"
    r"([A-Z0-9][A-Z0-9/-]*\d[A-Z0-9/-]*)"
)
RE_PO = re.compile(r"\bPO-\d{4}-\d{3,}\b")
RE_GSTIN = re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][A-Z0-9]Z[A-Z0-9]\b")
RE_VENDOR_LABEL = re.compile(r"(?im)^[ \t]*(?:vendor|consignor|supplier)[ \t]*:[ \t]*(.+?)[ \t]*$")
RE_CURRENCY_LABEL = re.compile(r"(?im)\bcurrency[ \t]*:[ \t]*([A-Z]{3})\b")
RE_CURRENCY_TOKEN = re.compile(r"\b(INR|USD|EUR|GBP)\b|Rs\.?(?=\s*\d)|₹")
RE_SUBTOTAL = re.compile(rf"(?i:\bsub[- ]?total)[ \t]*:?[ \t]*{CUR}?[ \t]*{NUM}")
RE_GST = re.compile(rf"(?i:\b(?:GST|tax)\b)(?:[ \t]*\(?\d+(?:\.\d+)?%\)?)?[ \t]*:?[ \t]*{CUR}?[ \t]*{NUM}")
RE_TOTAL = re.compile(rf"(?i:\b(?:grand[ \t]+)?total(?:[ \t]+payable)?)[ \t]*:?[ \t]*{CUR}?[ \t]*{NUM}")
RE_INLINE_TOTAL = re.compile(rf"(?i:\bGST\b)[^=\n]*=[ \t]*{CUR}?[ \t]*{NUM}")
RE_ACCOUNT = re.compile(
    r"(?i:A/C|account(?:[ \t]+number)?|bank|wire|remit[ \t]+to|pay[ \t]+to)[ \t]*:?[ \t]*"
    r"(?i:account)?[ \t]*:?[ \t]*((?:[A-Z]{2}-)?\d{9,18})\b"
)
RE_IFSC = re.compile(r"\b([A-Z]{4}0[A-Z0-9]{6}|SWIFT-[A-Z0-9]{8,11})\b")
VENDOR_NAME_OK = re.compile(r"^[A-Za-z0-9&.,()' -]+$")

# Line item shapes seen in the wild, most specific first.
LINE_PATTERNS = [
    # BOLT-M8 | Stainless M8 Bolts | Qty: 20 | Rate: Rs 800 | Amount: Rs 16,000
    re.compile(
        rf"(?P<sku>{SKU})[ \t]*\|[ \t]*(?P<desc>[^|\n]+?)[ \t]*\|[ \t]*Qty:?[ \t]*(?P<qty>[\d,]+)[ \t]*\|"
        rf"[ \t]*Rate:?[ \t]*{CUR}?[ \t]*(?P<price>[\d,]+(?:\.\d+)?)[ \t]*\|[ \t]*Amount:?[ \t]*{CUR}?[ \t]*(?P<amt>[\d,]+(?:\.\d+)?)"
    ),
    # Item: Dedicated Node | SKU: GPU-NODE-M | Qty 1 x INR 65,000 = INR 65,000
    re.compile(
        rf"Item:[ \t]*(?P<desc>[^|\n]+?)[ \t]*\|[ \t]*SKU:[ \t]*(?P<sku>{SKU})[ \t]*\|[ \t]*Qty[ \t]*(?P<qty>[\d,]+)[ \t]*x"
        rf"[ \t]*{CUR}?[ \t]*(?P<price>[\d,]+(?:\.\d+)?)(?:[ \t]*=[ \t]*{CUR}?[ \t]*(?P<amt>[\d,]+(?:\.\d+)?))?"
    ),
    # Description: BLR to DEL Air Cargo (FRT-BLR-DEL) | Qty: 1 | Unit Price: 32000 INR
    re.compile(
        rf"Description:[ \t]*(?P<desc>[^|\n]+?)[ \t]*\|[ \t]*Qty:?[ \t]*(?P<qty>[\d,]+)[ \t]*\|"
        rf"[ \t]*Unit[ \t]+Price:?[ \t]*{CUR}?[ \t]*(?P<price>[\d,]+(?:\.\d+)?)"
    ),
    # 14 x 2-inch Ball Valve (VALVE-2IN) @ Rs 1,500 = Rs 21,000   /   1 x Plan = USD 450.00
    re.compile(
        rf"(?:^|(?<=[\s:]))(?P<qty>\d[\d,]*)[ \t]*x[ \t]+(?P<desc>[^@=|+\n]+?)[ \t]*"
        rf"(?:@[ \t]*{CUR}?[ \t]*(?P<price>[\d,]+(?:\.\d+)?))?[ \t]*"
        rf"(?:=[ \t]*{CUR}?[ \t]*(?P<amt>[\d,]+(?:\.\d+)?))?(?=[ \t]*(?:\+|$))",
        re.M,
    ),
]
SKU_SUFFIX = re.compile(rf"^(?P<desc>.*?)[ \t]*\((?P<sku>{SKU})\)$")


def _unique(values: list[str], field: str, ex: Extraction) -> str | None:
    distinct = list(dict.fromkeys(values))
    if len(distinct) > 1:
        ex.ambiguous.append(field)
        return None
    return distinct[0] if distinct else None


def _line_of(text: str, pos: int) -> str:
    start = text.rfind("\n", 0, pos) + 1
    end = text.find("\n", pos)
    return text[start : end if end != -1 else len(text)].strip()


def _find_amount(regex: re.Pattern, text: str, field: str, ex: Extraction) -> None:
    hits = [(m, parse_amount(m.group(1))) for m in regex.finditer(text)]
    hits = [(m, v) for m, v in hits if v is not None]
    values = list(dict.fromkeys(v for _, v in hits))
    if len(values) > 1:
        ex.ambiguous.append(field)
    elif values:
        setattr(ex, field, values[0])
        ex.evidence[field] = _line_of(text, hits[0][0].start())


def classify(text: str) -> str:
    if NOT_INVOICE_MARKERS.search(text):
        return DOC_NOT_INVOICE
    if INVOICE_WORD.search(text) or RE_TOTAL.search(text):
        return DOC_INVOICE
    return DOC_NOT_INVOICE


class OfflineExtractor:
    """Deterministic extractor. Finds nothing rather than guessing."""

    name = "offline-rules"

    def extract(self, doc: Document) -> Extraction:
        if doc.kind == "csv" and doc.structured:
            return self._from_csv(doc)
        return self._from_text(doc.text, doc.kind)

    # ------------------------------------------------------------ text
    def _from_text(self, text: str, kind: str) -> Extraction:
        ex = Extraction(extractor=self.name, doc_type=classify(text))
        if ex.doc_type == DOC_NOT_INVOICE:
            marker = NOT_INVOICE_MARKERS.search(text)
            ex.evidence["doc_type"] = _line_of(text, marker.start()) if marker else "no invoice wording or total"
            return ex

        if m := RE_FROM.search(text):
            ex.sender_email, ex.evidence["sender_email"] = m.group(1).lower(), _line_of(text, m.start())

        inv = [(m.group(1), m.start()) for m in RE_INVOICE_NO.finditer(text)]
        ex.invoice_number = _unique([v for v, _ in inv], "invoice_number", ex)
        if ex.invoice_number:
            ex.evidence["invoice_number"] = _line_of(text, next(p for v, p in inv if v == ex.invoice_number))

        pos = [(m.group(0), m.start()) for m in RE_PO.finditer(text)]
        ex.po_number = _unique([v for v, _ in pos], "po_number", ex)
        if ex.po_number:
            ex.evidence["po_number"] = _line_of(text, pos[0][1])

        gst_ids = [(m.group(0), m.start()) for m in RE_GSTIN.finditer(text)]
        ex.gstin = _unique([v for v, _ in gst_ids], "gstin", ex)
        if ex.gstin:
            ex.evidence["gstin"] = _line_of(text, gst_ids[0][1])

        self._vendor_name(text, kind, ex)
        self._currency(text, ex)

        _find_amount(RE_SUBTOTAL, text, "subtotal", ex)
        _find_amount(RE_GST, text, "gst", ex)
        _find_amount(RE_TOTAL, text, "grand_total", ex)
        if ex.grand_total is None and "grand_total" not in ex.ambiguous:
            _find_amount(RE_INLINE_TOTAL, text, "grand_total", ex)

        accts = [(m.group(1), m.start()) for m in RE_ACCOUNT.finditer(text)]
        ex.bank_account = _unique([v for v, _ in accts], "bank_account", ex)
        if ex.bank_account:
            ex.evidence["bank_account"] = _line_of(text, accts[0][1])
        ifscs = [(m.group(1), m.start()) for m in RE_IFSC.finditer(text)]
        ex.ifsc = _unique([v for v, _ in ifscs], "ifsc", ex)
        if ex.ifsc:
            ex.evidence["ifsc"] = _line_of(text, ifscs[0][1])

        ex.line_items = self._line_items(text)
        return ex

    def _vendor_name(self, text: str, kind: str, ex: Extraction) -> None:
        name, quote = None, None
        if m := RE_VENDOR_LABEL.search(text):
            name = re.split(r"[ \t]*\((?:GSTIN|GST)", m.group(1))[0].strip()
            quote = _line_of(text, m.start())
        elif kind == "ocr":
            # OCR dumps put the letterhead first: "Vendor Name | GSTIN ..."
            for line in text.splitlines():
                line = line.strip()
                if line and not re.fullmatch(r"(?i)tax\s+invoice", line):
                    name, quote = re.split(r"[ \t]*\||[ \t]+GSTIN", line)[0].strip(), line
                    break
        # Garbled OCR ("Ap#x Indu$trial Supp...") is unreadable, not an unknown vendor.
        if name and VENDOR_NAME_OK.match(name) and "..." not in name:
            ex.vendor_name, ex.evidence["vendor_name"] = name, quote

    def _currency(self, text: str, ex: Extraction) -> None:
        tokens = []
        for m in RE_CURRENCY_TOKEN.finditer(text):
            tok = m.group(1) or "INR"  # "Rs" and "₹" mean INR
            tokens.append(tok)
        label = RE_CURRENCY_LABEL.search(text)
        if label:
            tokens.append(label.group(1).upper())
        distinct = set(tokens)
        if len(distinct) > 1:
            ex.ambiguous.append("currency")
        elif distinct:
            ex.currency = distinct.pop()
            src = label or RE_CURRENCY_TOKEN.search(text)
            ex.evidence["currency"] = _line_of(text, src.start())

    def _line_items(self, text: str) -> list[LineItem]:
        items: list[LineItem] = []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            for pat in LINE_PATTERNS:
                m = pat.search(line)
                if not m:
                    continue
                g = m.groupdict()
                desc, sku = (g.get("desc") or "").strip(), g.get("sku")
                if not sku and (sm := SKU_SUFFIX.match(desc)):
                    desc, sku = sm.group("desc"), sm.group("sku")
                item = LineItem(
                    description=desc or None,
                    sku=sku,
                    qty=parse_amount(g.get("qty")),
                    unit_price=parse_amount(g.get("price")),
                    amount=parse_amount(g.get("amt")),
                    quote=line,
                )
                _fill_derived(item)
                items.append(item)
                break
        return items

    # ------------------------------------------------------------- csv
    def _from_csv(self, doc: Document) -> Extraction:
        rows = doc.structured["rows"]
        ex = Extraction(extractor="csv-parser", doc_type=DOC_INVOICE)
        cols = {
            "invoice_number": "invoice_no",
            "vendor_name": "vendor_name",
            "po_number": "po_number",
            "currency": "currency",
            "bank_account": "bank_account",
            "ifsc": "ifsc",
            "gstin": "gstin",
        }
        for field, col in cols.items():
            vals = [(r.get(col) or "").strip() for r in rows if (r.get(col) or "").strip()]
            v = _unique(vals, field, ex)
            if v:
                setattr(ex, field, v.upper() if field == "currency" else v)
                ex.evidence[field] = f"{col}={v}"
        for field, col in (("gst", "gst_amount"), ("grand_total", "grand_total"), ("subtotal", "subtotal")):
            vals = [parse_amount(r.get(col)) for r in rows if (r.get(col) or "").strip()]
            if any(v is None for v in vals):
                ex.ambiguous.append(field)  # present but unparseable
                continue
            distinct = list(dict.fromkeys(vals))
            if len(distinct) > 1:
                ex.ambiguous.append(field)
            elif distinct:
                setattr(ex, field, distinct[0])
                ex.evidence[field] = f"{col}={rows[0][col].strip()}"
        for r in rows:
            item = LineItem(
                description=(r.get("description") or "").strip() or None,
                sku=(r.get("sku") or "").strip() or None,
                qty=parse_amount(r.get("qty")),
                unit_price=parse_amount(r.get("unit_price")),
                amount=parse_amount(r.get("amount")) if r.get("amount") else None,
                # " | " not ",": a comma-joined "500,45" would read back as 50045
                quote=" | ".join((r.get(c) or "").strip() for c in ("sku", "description", "qty", "unit_price")),
            )
            _fill_derived(item)
            ex.line_items.append(item)
        return ex


def _fill_derived(item: LineItem) -> None:
    if item.amount is None and item.qty is not None and item.unit_price is not None:
        item.amount = item.qty * item.unit_price
        item.derived.append("amount")
    elif item.unit_price is None and item.qty and item.amount is not None:
        item.unit_price = item.amount / item.qty
        item.derived.append("unit_price")


# ------------------------------------------------------------------ grounding

_WS = re.compile(r"\s+")
_NUM_TOKEN = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _norm(s: str) -> str:
    return _WS.sub(" ", s).strip().upper()


def _numbers_in(s: str) -> set[Decimal]:
    out = set()
    for tok in _NUM_TOKEN.findall(s):
        v = parse_amount(tok)
        if v is not None:
            out.add(v)
    return out


def _quote_in_source(quote: str | None, source: str) -> bool:
    if not quote:
        return False
    q = _norm(quote)
    if q in source:
        return True
    # CSV evidence is "column=value": the value itself must be in the row text.
    if "=" in quote and not quote.startswith("="):
        return _norm(quote.split("=", 1)[1]) in source
    return False


def _value_in_quote(field: str, value, quote: str) -> bool:
    if field in MONEY_FIELDS:
        return value in _numbers_in(quote)
    if field == "currency":
        q = _norm(quote)
        return value in q or (value == "INR" and ("RS" in q or "₹" in q))
    return _norm(str(value)) in _norm(quote)


def ground(doc: Document, ex: Extraction) -> Extraction:
    """Drop every extracted value that can't be traced to the source text.

    This is what makes the LLM safe to use: a value it invents (or that an
    injected instruction talks it into) has no quote in the document, so it
    never reaches the rules. Dropped fields are listed in ex.ungrounded and
    the rules escalate on them.
    """
    source = _norm(doc.text)
    for field in SCALAR_FIELDS:
        value = getattr(ex, field)
        if value is None:
            continue
        quote = ex.evidence.get(field)
        if not (_quote_in_source(quote, source) and _value_in_quote(field, value, quote)):
            setattr(ex, field, None)
            ex.evidence.pop(field, None)
            ex.ungrounded.append(field)
    kept = []
    for i, item in enumerate(ex.line_items):
        nums = _numbers_in(item.quote or "")
        ok = _quote_in_source(item.quote, source) or (doc.kind == "csv" and _csv_line_ok(item, source))
        for attr in ("qty", "unit_price", "amount"):
            v = getattr(item, attr)
            if v is not None and attr not in item.derived and v not in nums:
                ok = False
        if ok:
            kept.append(item)
        else:
            ex.ungrounded.append(f"line_items[{i}]")
    ex.line_items = kept
    if ex.doc_type not in (DOC_INVOICE, DOC_NOT_INVOICE):
        ex.doc_type = DOC_UNKNOWN
    return ex


def _csv_line_ok(item: LineItem, source: str) -> bool:
    parts = [p for p in (item.sku, item.description) if p]
    return bool(parts) and all(_norm(p) in source for p in parts)
