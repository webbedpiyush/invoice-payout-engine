"""Shared builders: a small synthetic ERP and an invoice text template."""

from __future__ import annotations

import hashlib
from decimal import Decimal

from payout_engine.extract import OfflineExtractor, ground
from payout_engine.loaders import ERP
from payout_engine.models import Document
from payout_engine.rules import BatchState, evaluate


def erp(**overrides) -> ERP:
    vendors = {
        "VND-1": {"vendor_id": "VND-1", "name": "Acme Tools Pvt Ltd", "gstin": "29AAAAA1111A1Z1", "status": "active",
                  "bank_account": "111122223333", "ifsc": "HDFC0000001", "email_domain": "acme.in"},
        "VND-2": {"vendor_id": "VND-2", "name": "Globex Supplies", "gstin": "27BBBBB2222B1Z2", "status": "active",
                  "bank_account": "444455556666", "ifsc": "ICIC0000002", "email_domain": "globex.in"},
    }
    pos = {
        "PO-2026-100": {"po_number": "PO-2026-100", "vendor_id": "VND-1", "status": "open", "currency": "INR",
                        "gst_rate": 0.18, "items": [{"sku": "WIDGET-A", "description": "Widget A", "qty": 100, "unit_price": 1000}],
                        "subtotal": 100000, "gst": 18000, "total": 118000},
    }
    past = overrides.pop("past_payouts", [])
    for k, v in overrides.items():
        (vendors if k.startswith("VND") else pos)[k] = v
    return ERP(vendors=vendors, purchase_orders=pos, past_payouts=past)


def invoice_text(
    inv="ACM-001", qty=10, price=1000, amount=None, gst=None, total=None, po="PO-2026-100",
    vendor="Acme Tools Pvt Ltd", bank="111122223333", ifsc="HDFC0000001", sender="billing@acme.in",
    currency="INR", sku="WIDGET-A", extra="",
):
    amount = qty * price if amount is None else amount
    gst = round(Decimal(amount) * Decimal("0.18")) if gst is None else gst
    total = Decimal(amount) + Decimal(gst) if total is None else total
    lines = [
        f"From: {sender}" if sender else "",
        f"Subject: Invoice {inv}",
        f"Vendor: {vendor}" if vendor else "",
        f"Invoice No: {inv}",
        f"PO: {po}" if po else "",
        f"Currency: {currency}",
        f"{qty} x Widget A ({sku}) @ Rs {price:,} = Rs {amount:,}",
        f"GST 18%: Rs {gst:,}",
        f"Grand Total: Rs {total:,}",
        f"Bank: {bank} | IFSC: {ifsc}" if bank else "",
        extra,
    ]
    return "\n".join(l for l in lines if l)


def make_doc(text: str, name: str = "inv.txt") -> Document:
    return Document(name, name, hashlib.sha256(text.encode()).hexdigest(), "email", text)


def decide(text: str, the_erp: ERP | None = None, state: BatchState | None = None, name: str = "inv.txt"):
    d = make_doc(text, name)
    return evaluate(d, ground(d, OfflineExtractor().extract(d)), the_erp or erp(), state or BatchState())
