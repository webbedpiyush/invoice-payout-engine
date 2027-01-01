"""Re-running, duplicate files, overlapping runs and crashes must never create a second payout."""

import json
import shutil
import sqlite3
import threading
from pathlib import Path

import pytest

from payout_engine import pipeline
from payout_engine.ledger import Ledger, UnsafePayout
from payout_engine.models import Decision
from payout_engine.pipeline import run

DATA = Path(__file__).resolve().parent.parent / "data"
EXPECTED_KEYS = {"APX-2026-901", "BP-2026-0519", "SF-2026-801"}


@pytest.fixture
def workdir(tmp_path):
    shutil.copytree(DATA, tmp_path / "data")
    return tmp_path


def _rows(db):
    return sqlite3.connect(db).execute("SELECT invoice_number FROM payouts").fetchall()


def test_rerun_creates_no_new_payouts_and_same_decisions(workdir):
    out = workdir / "out"
    first = run(workdir / "data", out)
    second = run(workdir / "data", out)
    third = run(workdir / "data", out)

    assert {r["invoice_number"] for r in first.ledger_rows} == EXPECTED_KEYS
    assert second.ledger_rows == first.ledger_rows == third.ledger_rows
    assert sum(r.ledger_action == "inserted" for r in first.records) == 3
    assert sum(r.ledger_action == "inserted" for r in second.records) == 0
    assert sum(r.ledger_action == "already_in_ledger" for r in second.records) == 3
    # decisions are stable across runs, reason codes included
    summary = lambda res: [(r.document_id, r.decision, r.reason_codes) for r in res.records]
    assert summary(first) == summary(second) == summary(third)


def test_duplicate_files_in_one_batch_pay_once(workdir):
    inc = workdir / "data" / "incoming"
    original = (inc / "01_apex_bolts_email.txt").read_text()
    shutil.copy(inc / "01_apex_bolts_email.txt", inc / "19_exact_copy.txt")
    # same invoice, new filename and layout, invoice number still readable
    (inc / "20_reformatted.txt").write_text(
        original.replace("Invoice No: ", "Invoice Number:   ").replace("Rs ", "Rs. ").replace("\n", "\n\n")
    )
    # same invoice with the number mangled: the key can't match it, the fingerprint must
    (inc / "21_number_mangled.txt").write_text(original.replace("APX-2026-901", "apx 2026 901"))

    res = run(workdir / "data", workdir / "out")
    by_id = {r.document_id: r for r in res.records}
    assert [r["invoice_number"] for r in res.ledger_rows].count("APX-2026-901") == 1
    assert len(res.ledger_rows) == 3
    for dup in ("19_exact_copy.txt", "20_reformatted.txt"):
        assert by_id[dup].decision == Decision.REJECT
        assert "DUPLICATE_IN_BATCH" in by_id[dup].reason_codes
    mangled = by_id["21_number_mangled.txt"]
    assert mangled.decision == Decision.ESCALATE_TO_HUMAN
    assert "POSSIBLE_DUPLICATE" in mangled.reason_codes


def test_resend_in_a_later_batch_is_rejected_as_already_paid(workdir):
    run(workdir / "data", workdir / "out")
    later = workdir / "later"
    later.mkdir()
    (later / "resend.txt").write_text(
        (workdir / "data" / "incoming" / "01_apex_bolts_email.txt").read_text().replace("Hi Finance team", "Hi again")
    )
    res = run(workdir / "data", workdir / "out", incoming_dir=later)
    [rec] = res.records
    assert rec.decision == Decision.REJECT and "DUPLICATE_ALREADY_PAID" in rec.reason_codes
    assert len(res.ledger_rows) == 3


def test_overlapping_runs_on_one_ledger_pay_once(workdir):
    db = workdir / "shared.sqlite"
    errors = []

    def go(i):
        try:
            run(workdir / "data", workdir / f"out{i}", db_path=db)
        except Exception as e:  # pragma: no cover - reported below
            errors.append(e)

    threads = [threading.Thread(target=go, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert sorted(r[0] for r in _rows(db)) == sorted(EXPECTED_KEYS)


def test_database_itself_refuses_a_second_row_for_a_key(workdir):
    res = run(workdir / "data", workdir / "out")
    rec = next(r for r in res.records if r.ledger_action == "inserted")
    ledger = Ledger(workdir / "out" / "ledger.sqlite")
    vendor = json.loads((workdir / "data" / "vendors.json").read_text())
    vendor = next(v for v in vendor if v["vendor_id"] == rec.vendor_id)
    assert ledger.queue(rec, vendor, "other-run", "2027-01-01T00:00:00+00:00") is False
    assert len(ledger.export()) == 3


def test_ledger_refuses_anything_not_cleanly_approved(workdir):
    res = run(workdir / "data", workdir / "out")
    escalated = next(r for r in res.records if r.document_id.startswith("06_"))
    escalated.decision = Decision.AUTO_APPROVE  # simulate a bug upstream
    escalated.idempotency_key = "f" * 64
    vendor = {"vendor_id": escalated.vendor_id, "status": "active", "name": "x", "bank_account": "1", "ifsc": "1"}
    with pytest.raises(UnsafePayout):
        Ledger(workdir / "out" / "ledger.sqlite").queue(escalated, vendor, "r", "t")


def test_crash_mid_run_leaves_no_partial_payouts(workdir, monkeypatch):
    calls = {"n": 0}
    real_queue = Ledger.queue

    def flaky_queue(self, *a, **k):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("disk full")
        return real_queue(self, *a, **k)

    monkeypatch.setattr(Ledger, "queue", flaky_queue)
    with pytest.raises(RuntimeError):
        run(workdir / "data", workdir / "out")
    assert _rows(workdir / "out" / "ledger.sqlite") == []  # first insert rolled back too

    monkeypatch.setattr(Ledger, "queue", real_queue)
    assert len(run(workdir / "data", workdir / "out").ledger_rows) == 3


def test_extractor_crash_escalates_instead_of_skipping(workdir):
    class Boom:
        name = "boom"

        def extract(self, doc):
            raise TimeoutError("model timed out")

    res = run(workdir / "data", workdir / "out", extractor=Boom())
    assert len(res.records) == 18
    assert all(r.decision == Decision.ESCALATE_TO_HUMAN for r in res.records)
    assert all(r.reason_codes == ["EXTRACTION_FAILED"] for r in res.records)
    assert res.ledger_rows == []


def test_outputs_are_written(workdir):
    res = run(workdir / "data", workdir / "out")
    decisions = json.loads(res.decisions_path.read_text())
    assert decisions["run"]["counts"] == {"AUTO_APPROVE": 3, "ESCALATE_TO_HUMAN": 5, "REJECT": 10}
    assert len(json.loads(res.ledger_path.read_text())) == 3
    assert not list((workdir / "out").glob("*.tmp"))
