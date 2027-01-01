from decimal import Decimal
from pathlib import Path

from payout_engine.loaders import load_batch, load_erp, load_file
from payout_engine.models import norm_invoice_no, parse_amount

DATA = Path(__file__).resolve().parent.parent / "data"


def test_parse_amount_formats():
    assert parse_amount("Rs 16,000") == Decimal("16000")
    assert parse_amount("INR 65,000") == Decimal("65000")
    assert parse_amount("450.00") == Decimal("450.00")
    assert parse_amount(26560) == Decimal("26560")
    assert parse_amount("37760 INR") == Decimal("37760")


def test_parse_amount_refuses_garbage():
    assert parse_amount("1,01,000") == Decimal("101000")  # Indian grouping
    for bad in ("[UNREADABLE]", "", "12,3a4", None, True, "1.2.3", "11,8", "1,2345", "16,000,"):
        assert parse_amount(bad) is None


def test_invoice_number_normalisation_collapses_formatting():
    assert norm_invoice_no("BP-2026-0519") == norm_invoice_no("bp 2026 0519") == "BP20260519"
    assert norm_invoice_no("---") is None


def test_batch_loads_every_file_in_sorted_order():
    docs = load_batch(DATA / "incoming")
    assert [d.source_file for d in docs] == sorted(p.name for p in (DATA / "incoming").iterdir())
    assert len(docs) == 18
    kinds = {d.source_file: d.kind for d in docs}
    assert kinds["03_bharat_cartons.csv"] == "csv"
    assert kinds["02_cloudscale_gpu_ocr.json"] == "ocr"
    assert kinds["01_apex_bolts_email.txt"] == "email"


def test_csv_groups_rows_by_invoice(tmp_path):
    f = tmp_path / "multi.csv"
    f.write_text(
        "invoice_no,sku,qty\n"
        "A-1,X,1\n"
        "A-1,Y,2\n"
        "B-2,Z,3\n"
    )
    docs = load_file(f)
    assert [d.doc_id for d in docs] == ["multi.csv#A-1", "multi.csv#B-2"]
    assert len(docs[0].structured["rows"]) == 2


def test_broken_json_is_kept_with_load_error(tmp_path):
    f = tmp_path / "bad.json"
    f.write_text("{not json")
    [doc] = load_file(f)
    assert doc.load_error and doc.kind == "unknown"


def test_erp_indexes():
    erp = load_erp(DATA)
    assert erp.vendors["VND-105"]["status"] == "suspended"
    assert erp.purchase_orders["PO-2026-009"]["status"] == "closed"
    assert erp.past_payouts[0]["invoice_number"] == "BP-2026-0412"
