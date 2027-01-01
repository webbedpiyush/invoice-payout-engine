"""Idempotent payout ledger on SQLite.

"Never pay twice" is enforced by the database, not by application code:
idempotency_key is the PRIMARY KEY and inserts are ON CONFLICT DO NOTHING.
A run holds a write lock (BEGIN IMMEDIATE) from the first ledger read to the
commit, so two overlapping runs are serialised instead of both passing the
PO-balance check and both queueing.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any

from .models import Decision, DecisionRecord

SCHEMA = """
CREATE TABLE IF NOT EXISTS payouts (
    idempotency_key TEXT PRIMARY KEY,
    payout_id       TEXT NOT NULL UNIQUE,
    vendor_id       TEXT NOT NULL,
    vendor_name     TEXT NOT NULL,
    invoice_number  TEXT NOT NULL,
    po_number       TEXT NOT NULL,
    amount          TEXT NOT NULL,   -- Decimal as text; never a float
    currency        TEXT NOT NULL,
    bank_account    TEXT NOT NULL,   -- from vendors.json, never from the invoice
    ifsc            TEXT NOT NULL,
    document_id     TEXT NOT NULL,
    source_file     TEXT NOT NULL,
    source_sha256   TEXT NOT NULL,
    run_id          TEXT NOT NULL,
    queued_at       TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'QUEUED'
)
"""


class UnsafePayout(Exception):
    """Raised if something that should never be paid reaches the ledger."""


class Ledger:
    def __init__(self, path: Path | str):
        self.conn = sqlite3.connect(str(path), isolation_level=None, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(SCHEMA)

    # -- transaction
    def begin(self) -> None:
        self.conn.execute("BEGIN IMMEDIATE")

    def commit(self) -> None:
        self.conn.execute("COMMIT")

    def rollback(self) -> None:
        if self.conn.in_transaction:
            self.conn.execute("ROLLBACK")

    def close(self) -> None:
        self.conn.close()

    # -- LedgerView
    def get(self, key: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM payouts WHERE idempotency_key = ?", (key,)).fetchone()
        return dict(row) if row else None

    def billed_on_po(self, po_number: str, exclude_key: str | None) -> Decimal:
        rows = self.conn.execute(
            "SELECT amount FROM payouts WHERE po_number = ? AND idempotency_key IS NOT ?", (po_number, exclude_key)
        ).fetchall()
        return sum((Decimal(r["amount"]) for r in rows), Decimal(0))

    # -- write
    def queue(self, rec: DecisionRecord, vendor: dict[str, Any], run_id: str, now: str) -> bool:
        """Insert one payout. Returns False if the key was already there."""
        assert_payable(rec, vendor)
        cur = self.conn.execute(
            """INSERT INTO payouts (idempotency_key, payout_id, vendor_id, vendor_name, invoice_number, po_number,
                   amount, currency, bank_account, ifsc, document_id, source_file, source_sha256, run_id, queued_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(idempotency_key) DO NOTHING""",
            (
                rec.idempotency_key,
                "PAYOUT-" + rec.idempotency_key[:12].upper(),
                vendor["vendor_id"],
                vendor["name"],
                rec.extraction.invoice_number,
                rec.po_number,
                str(rec.payable_amount),
                rec.extraction.currency,
                vendor["bank_account"],
                vendor["ifsc"],
                rec.document_id,
                rec.source_file,
                rec.source_sha256,
                run_id,
                now,
            ),
        )
        return cur.rowcount == 1

    def export(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM payouts ORDER BY queued_at, document_id").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            a = Decimal(d["amount"])
            d["amount"] = int(a) if a == a.to_integral_value() else d["amount"]
            out.append(d)
        return out


def assert_payable(rec: DecisionRecord, vendor: dict[str, Any]) -> None:
    """Last line of defence, independent of the rule code that produced rec."""
    from .rules import AUTO_APPROVAL_CAP, BASE_CURRENCY

    problems = []
    if rec.decision != Decision.AUTO_APPROVE:
        problems.append(f"decision is {rec.decision}")
    if any(not c.passed for c in rec.checks):
        problems.append("has failed checks")
    if not rec.idempotency_key:
        problems.append("no idempotency key")
    if rec.payable_amount is None or rec.payable_amount <= 0 or rec.payable_amount > AUTO_APPROVAL_CAP:
        problems.append(f"amount {rec.payable_amount}")
    if rec.extraction.currency != BASE_CURRENCY:
        problems.append(f"currency {rec.extraction.currency}")
    if vendor.get("status") != "active" or vendor.get("vendor_id") != rec.vendor_id:
        problems.append("vendor not active or not the resolved vendor")
    if problems:
        raise UnsafePayout(f"{rec.document_id}: {'; '.join(problems)}")
