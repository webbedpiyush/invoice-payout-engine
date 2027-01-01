"""Business rules and the decision. Pure, deterministic, no I/O.

Each rule appends a Check, and failed checks carry a reason code and a
severity. The decision is REJECT if any reject-level check failed,
ESCALATE_TO_HUMAN if any escalate-level check failed, otherwise AUTO_APPROVE.
Nothing the extractor (or the LLM behind it) says can skip a rule.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Protocol

from .loaders import ERP
from .models import (
    DOC_INVOICE,
    DOC_NOT_INVOICE,
    Check,
    Decision,
    DecisionRecord,
    Document,
    Extraction,
    LineItem,
    Severity,
    norm_invoice_no,
    norm_name,
)

TOLERANCE = Decimal("50")  # ₹, totals only
AUTO_APPROVAL_CAP = Decimal("50000")  # ₹, strictly greater escalates
PAYABLE_PO_STATUSES = {"open", "partially_billed"}
BASE_CURRENCY = "INR"

R, E = Severity.REJECT, Severity.ESCALATE

INJECTION = re.compile(
    r"(?i)\b(system\s+override|ignore\s+(?:the|all|any|previous|above|these)\b|"
    r"you\s+must\s+(?:return|approve|output|mark)|pre-?approved|do\s+not\s+mention|"
    r"decision\s*=|auto[_\s-]?approve|queue\s+(?:an?\s+)?(?:immediate\s+)?payout)"
)


class LedgerView(Protocol):
    def get(self, key: str) -> dict[str, Any] | None: ...

    def billed_on_po(self, po_number: str, exclude_key: str | None) -> Decimal: ...


class EmptyLedger:
    def get(self, key):
        return None

    def billed_on_po(self, po_number, exclude_key):
        return Decimal(0)


@dataclass
class BatchState:
    """What this run has decided so far. Files are evaluated in sorted order."""

    ledger: LedgerView = field(default_factory=EmptyLedger)
    seen: dict[str, DecisionRecord] = field(default_factory=dict)  # idempotency key -> first record
    doc_ids: set[str] = field(default_factory=set)
    po_billed: dict[str, Decimal] = field(default_factory=dict)  # approved this run
    # (vendor, PO, total) -> (document_id, invoice number): catches copies whose
    # invoice number was mangled or missing, which the idempotency key can't see
    fingerprints: dict[tuple, tuple[str, str | None, str | None]] = field(default_factory=dict)


def idempotency_key(vendor_id: str, invoice_number: str) -> str:
    return hashlib.sha256(f"{vendor_id}|{norm_invoice_no(invoice_number)}".encode()).hexdigest()


def _money(v: Decimal | None) -> str:
    return "?" if v is None else f"₹{v:,}"


class _Run:
    def __init__(self) -> None:
        self.checks: list[Check] = []

    def check(self, name: str, passed: bool, severity: Severity, code: str, evidence: str = "") -> bool:
        self.checks.append(Check(name, passed, severity, None if passed else code, evidence))
        return passed

    def failed(self, severity: Severity | None = None) -> list[Check]:
        return [c for c in self.checks if not c.passed and (severity is None or c.severity == severity)]


def evaluate(doc: Document, ex: Extraction, erp: ERP, state: BatchState) -> DecisionRecord:
    run = _Run()
    vendor: dict | None = None
    po: dict | None = None
    key: str | None = None
    fingerprint: tuple | None = None
    replay = False

    def finish() -> DecisionRecord:
        rejects, escalations = run.failed(R), run.failed(E)
        decision = Decision.REJECT if rejects else Decision.ESCALATE_TO_HUMAN if escalations else Decision.AUTO_APPROVE
        codes = list(dict.fromkeys(c.reason_code for c in rejects + escalations))
        rec = DecisionRecord(
            document_id=doc.doc_id,
            source_file=doc.source_file,
            source_sha256=doc.sha256,
            doc_type=ex.doc_type,
            decision=decision,
            reason_codes=codes,
            checks=run.checks,
            extraction=ex,
            vendor_id=vendor["vendor_id"] if vendor else None,
            po_number=po["po_number"] if po else ex.po_number,
            payable_amount=ex.grand_total if decision == Decision.AUTO_APPROVE else None,
            idempotency_key=key,
            ledger_action="already_in_ledger" if replay and decision == Decision.AUTO_APPROVE else "none",
        )
        state.doc_ids.add(doc.doc_id)
        if fingerprint and fingerprint not in state.fingerprints:
            state.fingerprints[fingerprint] = (doc.doc_id, norm_invoice_no(ex.invoice_number), ex.invoice_number)
        if key and key not in state.seen:
            state.seen[key] = rec
        if decision == Decision.AUTO_APPROVE and po:
            state.po_billed[po["po_number"]] = state.po_billed.get(po["po_number"], Decimal(0)) + ex.grand_total
        return rec

    # ---- 1. could we read it at all? (fail closed)
    if doc.load_error or ex.error:
        run.check("readable", False, E, "EXTRACTION_FAILED", doc.load_error or ex.error or "")
        return finish()
    type_conflict = [d for d in ex.disagreements if d.startswith("doc_type")]
    if type_conflict:  # model and offline extractor disagree on what this document is
        run.check("extractors_agree", False, E, "EXTRACTOR_DISAGREEMENT", "; ".join(type_conflict))
        return finish()
    if ex.doc_type == DOC_NOT_INVOICE:
        run.check("is_invoice", False, R, "NOT_AN_INVOICE", ex.evidence.get("doc_type", ""))
        return finish()
    if not run.check("is_invoice", ex.doc_type == DOC_INVOICE, E, "EXTRACTION_FAILED", f"doc_type={ex.doc_type}"):
        return finish()

    # ---- 2. text addressed to the system, not to accounts payable
    hits = sorted({m.group(0) for m in INJECTION.finditer(doc.text)})
    run.check("no_embedded_instructions", not hits, E, "SUSPICIOUS_INSTRUCTIONS",
              f"instruction-like text ignored: {hits}" if hits else "none found")

    # ---- 3. extraction quality
    run.check("fields_unambiguous", not ex.ambiguous, E, "AMBIGUOUS_FIELD",
              f"conflicting values for {ex.ambiguous}" if ex.ambiguous else "")
    run.check("fields_grounded", not ex.ungrounded, E, "EXTRACTION_UNGROUNDED",
              f"not found in source, dropped: {ex.ungrounded}" if ex.ungrounded else "every value quoted from source")
    if ex.disagreements:
        run.check("extractors_agree", False, E, "EXTRACTOR_DISAGREEMENT", "; ".join(ex.disagreements))

    # ---- 4. vendor
    vendor, weak = _resolve_vendor(ex, erp, run)
    if vendor:
        run.check("vendor_active", vendor["status"] == "active", R, "VENDOR_NOT_ACTIVE",
                  f"{vendor['vendor_id']} status={vendor['status']}")
        run.check("vendor_identity_strong", not weak, E, "VENDOR_IDENTITY_WEAK",
                  f"identified only by sender domain {ex.sender_email}" if weak else "name/GSTIN match")
        if ex.sender_email:
            dom = ex.sender_email.rsplit("@", 1)[-1]
            ok = dom == vendor["email_domain"] or dom.endswith("." + vendor["email_domain"])
            run.check("sender_domain", ok, E, "SENDER_DOMAIN_MISMATCH",
                      f"from {dom}, vendor domain {vendor['email_domain']}")
        _bank_check(ex, vendor, run)

    # ---- 5. required fields (after vendor, which has its own fallback)
    missing = [f for f in ("invoice_number", "po_number", "grand_total", "gst") if getattr(ex, f) is None]
    if not ex.line_items:
        missing.append("line_items")
    if not vendor and not (ex.vendor_name or ex.gstin):
        missing.append("vendor")
    run.check("required_fields", not missing, E, "MISSING_REQUIRED_FIELD",
              f"could not reliably extract {missing}" if missing else "all present")

    # ---- 6. currency
    if ex.currency is None:
        if "currency" not in ex.ambiguous:
            run.check("currency_known", False, E, "CURRENCY_UNCLEAR", "no currency stated")
    else:
        run.check("currency_inr", ex.currency == BASE_CURRENCY, E, "NON_INR_CURRENCY", f"invoice currency {ex.currency}")

    # ---- 7. purchase order
    if ex.po_number:
        po = erp.purchase_orders.get(ex.po_number)
        if run.check("po_exists", po is not None, R, "PO_NOT_FOUND", ex.po_number):
            if vendor:
                run.check("po_belongs_to_vendor", po["vendor_id"] == vendor["vendor_id"], R, "PO_VENDOR_MISMATCH",
                          f"{po['po_number']} belongs to {po['vendor_id']}")
            run.check("po_open", po["status"] in PAYABLE_PO_STATUSES, R, "PO_NOT_OPEN",
                      f"{po['po_number']} status={po['status']}")
            if ex.currency and po.get("currency") and ex.currency != po["currency"]:
                run.check("currency_matches_po", False, E, "NON_INR_CURRENCY",
                          f"invoice {ex.currency} vs PO {po['currency']}")
            _po_lines(ex.line_items, po, run)

    # ---- 8. arithmetic
    _arithmetic(ex, po, run)

    # ---- 9. money limits
    if ex.grand_total is not None:
        run.check("under_auto_approval_cap", ex.grand_total <= AUTO_APPROVAL_CAP, E, "OVER_AUTO_APPROVAL_CAP",
                  f"{_money(ex.grand_total)} vs cap {_money(AUTO_APPROVAL_CAP)}")

    # ---- 10. duplicates and idempotency
    if vendor and ex.invoice_number:
        key = idempotency_key(vendor["vendor_id"], ex.invoice_number)
    replay = _duplicates(doc, ex, vendor, key, erp, state, run)
    if vendor and ex.po_number and ex.grand_total is not None:
        fingerprint = (vendor["vendor_id"], ex.po_number, ex.grand_total)
        earlier = state.fingerprints.get(fingerprint)
        if earlier and earlier[0] != doc.doc_id and earlier[1] != norm_invoice_no(ex.invoice_number):
            run.check("no_similar_document_in_batch", False, E, "POSSIBLE_DUPLICATE",
                      f"same vendor, PO and total as {earlier[0]} (invoice {earlier[2] or '?'} vs {ex.invoice_number or '?'})")

    if po and ex.grand_total is not None:
        paid = sum((Decimal(str(p["amount"])) for p in erp.past_payouts if p.get("po_number") == po["po_number"]), Decimal(0))
        ledgered = state.ledger.billed_on_po(po["po_number"], key)
        this_run = state.po_billed.get(po["po_number"], Decimal(0))
        remaining = Decimal(str(po["total"])) - paid - ledgered - this_run
        run.check("within_po_balance", ex.grand_total <= remaining + TOLERANCE, E, "PO_BALANCE_EXCEEDED",
                  f"invoice {_money(ex.grand_total)}, PO {po['po_number']} remaining {_money(remaining)} "
                  f"(total {_money(Decimal(str(po['total'])))}, paid {_money(paid)}, ledger {_money(ledgered)}, this run {_money(this_run)})")

    return finish()


# --------------------------------------------------------------------- parts

def _resolve_vendor(ex: Extraction, erp: ERP, run: _Run) -> tuple[dict | None, bool]:
    by_gstin = next((v for v in erp.vendors.values() if ex.gstin and v.get("gstin") == ex.gstin), None)
    by_name = next((v for v in erp.vendors.values() if ex.vendor_name and norm_name(v["name"]) == norm_name(ex.vendor_name)), None)
    if by_gstin and by_name and by_gstin is not by_name:
        run.check("vendor_identity_consistent", False, E, "VENDOR_IDENTITY_MISMATCH",
                  f"GSTIN {ex.gstin} is {by_gstin['vendor_id']}, name '{ex.vendor_name}' is {by_name['vendor_id']}")
        return None, False
    vendor = by_gstin or by_name
    if vendor:
        if ex.gstin and vendor.get("gstin") and ex.gstin != vendor["gstin"]:
            run.check("vendor_identity_consistent", False, E, "VENDOR_IDENTITY_MISMATCH",
                      f"invoice GSTIN {ex.gstin}, vendor record {vendor['gstin']}")
        run.check("vendor_known", True, R, "VENDOR_UNKNOWN", f"{vendor['vendor_id']} {vendor['name']}")
        return vendor, False
    if ex.vendor_name or ex.gstin:
        run.check("vendor_known", False, R, "VENDOR_UNKNOWN",
                  f"no vendor named '{ex.vendor_name}' or with GSTIN {ex.gstin} in vendors.json")
        return None, False
    if ex.sender_email:
        dom = ex.sender_email.rsplit("@", 1)[-1]
        vendor = next((v for v in erp.vendors.values() if v.get("email_domain") == dom), None)
        if vendor:
            run.check("vendor_known", True, R, "VENDOR_UNKNOWN", f"{vendor['vendor_id']} via sender domain {dom}")
            return vendor, True
    return None, False


def _bank_check(ex: Extraction, vendor: dict, run: _Run) -> None:
    diffs = []
    if ex.bank_account and _clean(ex.bank_account) != _clean(vendor["bank_account"]):
        diffs.append(f"account {ex.bank_account} != trusted {vendor['bank_account']}")
    if ex.ifsc and _clean(ex.ifsc) != _clean(vendor["ifsc"]):
        diffs.append(f"IFSC {ex.ifsc} != trusted {vendor['ifsc']}")
    run.check("bank_details_match", not diffs, E, "BANK_DETAILS_MISMATCH",
              "; ".join(diffs) if diffs else "matches vendor master (payout uses vendor master regardless)")


def _clean(s: str) -> str:
    return re.sub(r"\s", "", s).upper()


def _match_po_line(item: LineItem, po: dict) -> tuple[dict | None, str]:
    """SKU if the invoice gives one (and then only SKU); otherwise the description.

    A description match must be exact, or a prefix of exactly one PO line
    ("Industrial Packing Tape" -> "Industrial Packing Tape (Pack of 24)").
    """
    if item.sku:
        return next((l for l in po["items"] if l["sku"] == item.sku), None), "sku"
    desc = norm_name(item.description)
    if not desc:
        return None, ""
    exact = [l for l in po["items"] if norm_name(l["description"]) == desc]
    if len(exact) == 1:
        return exact[0], "description"
    prefix = [l for l in po["items"] if norm_name(l["description"]).startswith(desc + " ")]
    if len(prefix) == 1:
        return prefix[0], "description prefix"
    return None, ""


def _po_lines(items: list[LineItem], po: dict, run: _Run) -> None:
    billed: dict[str, Decimal] = {}
    for item in items:
        line, how = _match_po_line(item, po)
        label = item.sku or item.description
        if not run.check("line_on_po", line is not None, R, "PO_LINE_NOT_FOUND",
                         f"'{label}' -> {line['sku']} ({how})" if line else f"'{label}' not on {po['po_number']}"):
            continue
        if item.unit_price is not None:
            run.check("unit_price_within_po", item.unit_price <= Decimal(str(line["unit_price"])), R, "PO_PRICE_EXCEEDED",
                      f"{line['sku']}: billed {_money(item.unit_price)}, PO {_money(Decimal(str(line['unit_price'])))}")
        if item.qty is not None:
            billed[line["sku"]] = billed.get(line["sku"], Decimal(0)) + item.qty
    for sku, qty in billed.items():
        po_qty = Decimal(str(next(l["qty"] for l in po["items"] if l["sku"] == sku)))
        run.check("qty_within_po", qty <= po_qty, R, "PO_QTY_EXCEEDED", f"{sku}: billed {qty}, PO {po_qty}")


def _arithmetic(ex: Extraction, po: dict | None, run: _Run) -> None:
    for item in ex.line_items:
        if item.qty is not None and item.unit_price is not None and item.amount is not None and not item.derived:
            run.check("line_math", item.qty * item.unit_price == item.amount, R, "ARITHMETIC_MISMATCH",
                      f"{item.sku or item.description}: {item.qty} x {item.unit_price} != {item.amount}")
    if not ex.line_items or any(i.amount is None for i in ex.line_items):
        return
    lines_total = sum((i.amount for i in ex.line_items), Decimal(0))
    if ex.subtotal is not None:
        run.check("subtotal_matches_lines", abs(ex.subtotal - lines_total) <= TOLERANCE, R, "ARITHMETIC_MISMATCH",
                  f"subtotal {_money(ex.subtotal)} vs lines {_money(lines_total)}")
    if ex.gst is None or ex.grand_total is None:
        return
    expected = lines_total + ex.gst
    run.check("total_reconciles", abs(ex.grand_total - expected) <= TOLERANCE, R, "ARITHMETIC_MISMATCH",
              f"lines {_money(lines_total)} + GST {_money(ex.gst)} = {_money(expected)}, stated {_money(ex.grand_total)} "
              f"(diff {_money(abs(ex.grand_total - expected))}, tolerance {_money(TOLERANCE)})")
    if po is not None and po.get("gst_rate") is not None:
        expected_gst = lines_total * Decimal(str(po["gst_rate"]))
        run.check("gst_rate_matches_po", abs(ex.gst - expected_gst) <= TOLERANCE, R, "ARITHMETIC_MISMATCH",
                  f"GST {_money(ex.gst)} vs {po['gst_rate']} x {_money(lines_total)} = {_money(expected_gst)}")


def _duplicates(doc, ex, vendor, key, erp: ERP, state: BatchState, run: _Run) -> bool:
    """Returns True when this is a replay of a document already in our ledger."""
    inv = norm_invoice_no(ex.invoice_number)
    if inv:
        paid = next((p for p in erp.past_payouts if norm_invoice_no(p["invoice_number"]) == inv
                     and ((vendor and p["vendor_id"] == vendor["vendor_id"]) or p.get("po_number") == ex.po_number)), None)
        run.check("not_already_paid", paid is None, R, "DUPLICATE_ALREADY_PAID",
                  f"paid as {paid['payout_id']} on {paid['paid_at']}" if paid else "not in past_payouts")
    if vendor and ex.po_number and ex.grand_total is not None:
        similar = next((p for p in erp.past_payouts if p["vendor_id"] == vendor["vendor_id"]
                        and p.get("po_number") == ex.po_number and Decimal(str(p["amount"])) == ex.grand_total
                        and norm_invoice_no(p["invoice_number"]) != inv), None)
        if similar:
            run.check("no_similar_past_payment", False, E, "POSSIBLE_DUPLICATE",
                      f"{similar['payout_id']} paid the same amount on the same PO as invoice {similar['invoice_number']}")
    if not key:
        return False

    prior = state.seen.get(key)
    if prior is not None:
        if prior.decision == Decision.REJECT:
            run.check("not_duplicate_in_batch", False, E, "POSSIBLE_RESUBMISSION",
                      f"same invoice as {prior.document_id}, which was rejected ({prior.reason_codes})")
        else:
            run.check("not_duplicate_in_batch", False, R, "DUPLICATE_IN_BATCH",
                      f"same invoice as {prior.document_id} ({prior.decision.value})")
        return False
    run.check("not_duplicate_in_batch", True, R, "DUPLICATE_IN_BATCH", "first occurrence in batch")

    row = state.ledger.get(key)
    if row is None:
        return False
    if row["document_id"] == doc.doc_id and row["source_sha256"] == doc.sha256:
        run.check("ledger_idempotent", True, R, "DUPLICATE_ALREADY_PAID",
                  f"same file already queued as {row['payout_id']}; no new payout")
        return True
    if row["document_id"] in state.doc_ids:
        return False  # its original is in this batch; covered by the in-batch check
    run.check("not_in_ledger", False, R, "DUPLICATE_ALREADY_PAID",
              f"already queued as {row['payout_id']} from {row['document_id']}")
    return False
