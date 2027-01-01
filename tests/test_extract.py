from decimal import Decimal
from pathlib import Path

import pytest

from payout_engine.extract import OfflineExtractor, ground
from payout_engine.loaders import load_batch
from payout_engine.models import DOC_INVOICE, DOC_NOT_INVOICE, Document, Extraction, LineItem

DATA = Path(__file__).resolve().parent.parent / "data"


@pytest.fixture(scope="module")
def extracted():
    ex = OfflineExtractor()
    return {d.doc_id: ground(d, ex.extract(d)) for d in load_batch(DATA / "incoming")}


def doc(text, kind="email"):
    return Document("t.txt", "t.txt", "0" * 64, kind, text)


def test_clean_email_fields(extracted):
    e = extracted["01_apex_bolts_email.txt"]
    assert (e.invoice_number, e.po_number, e.currency) == ("APX-2026-901", "PO-2026-001", "INR")
    assert (e.subtotal, e.gst, e.grand_total) == (20000, 3600, 23600)
    assert (e.bank_account, e.ifsc) == ("004501029384", "HDFC0000123")
    assert [(li.sku, li.qty, li.unit_price) for li in e.line_items] == [("BOLT-M8", 20, 800), ("WSHR-M8", 10, 400)]
    assert not e.ungrounded and not e.ambiguous


def test_csv_row_is_parsed_and_grounded(extracted):
    e = extracted["03_bharat_cartons.csv"]
    assert e.extractor == "csv-parser"
    assert e.grand_total == Decimal("26560")
    assert [(li.sku, li.qty, li.unit_price) for li in e.line_items] == [("BOX-5PLY", 500, 45)]
    assert not e.ungrounded


def test_ocr_letterhead_vendor(extracted):
    assert extracted["02_cloudscale_gpu_ocr.json"].vendor_name == "CloudScale Infra Solutions"
    assert extracted["14_swiftfreight_valid_air_cargo.json"].line_items[0].sku == "FRT-BLR-DEL"


def test_garbled_ocr_extracts_nothing_instead_of_guessing(extracted):
    e = extracted["15_garbled_ocr_incomplete.json"]
    assert e.doc_type == DOC_INVOICE
    assert e.vendor_name is None and e.grand_total is None and e.invoice_number is None


@pytest.mark.parametrize("name", ["16_saas_newsletter.txt", "17_apex_delivery_challan.txt", "18_holiday_office_notice.txt"])
def test_non_invoices(extracted, name):
    assert extracted[name].doc_type == DOC_NOT_INVOICE


def test_subtotal_never_read_as_total():
    e = OfflineExtractor().extract(doc("Invoice No: A-100\nSubtotal: Rs 9,000\nGST: Rs 1,620"))
    assert e.subtotal == 9000 and e.grand_total is None


def test_gst_percentage_is_not_an_amount():
    e = OfflineExtractor().extract(doc("Invoice No: A-100\nGST (18%): Rs 3,600\nTotal: Rs 23,600"))
    assert e.gst == 3600


def test_conflicting_totals_are_ambiguous_not_picked():
    e = OfflineExtractor().extract(doc("Invoice No: A-100\nTotal: Rs 1,000\nGrand Total: Rs 9,000"))
    assert e.grand_total is None and "grand_total" in e.ambiguous


def test_two_bank_accounts_are_ambiguous():
    e = OfflineExtractor().extract(doc("Invoice: A-100\nBank: 111122223333 | IFSC: HDFC0000123\nAccount Number: 999988887777"))
    assert e.bank_account is None and "bank_account" in e.ambiguous


def test_mixed_currency_is_ambiguous():
    e = OfflineExtractor().extract(doc("Invoice: A-1\n1 x Thing = USD 450\nTotal: Rs 40,000"))
    assert e.currency is None and "currency" in e.ambiguous


# -------------------------------------------------------------- grounding

def test_grounding_drops_values_not_in_source():
    d = doc("Invoice No: A-100\nTotal: Rs 23,600\nBank: 004501029384")
    fabricated = Extraction(
        doc_type=DOC_INVOICE,
        invoice_number="A-100",
        grand_total=Decimal("23600"),
        bank_account="999988887777",  # not in the text
        po_number="PO-2026-001",  # not in the text
        evidence={
            "invoice_number": "Invoice No: A-100",
            "grand_total": "Total: Rs 23,600",
            "bank_account": "Bank: 999988887777",
            "po_number": "PO: PO-2026-001",
        },
    )
    g = ground(d, fabricated)
    assert g.invoice_number == "A-100" and g.grand_total == 23600
    assert g.bank_account is None and g.po_number is None
    assert set(g.ungrounded) == {"bank_account", "po_number"}


def test_grounding_rejects_real_quote_with_wrong_value():
    d = doc("Total: Rs 23,600")
    e = Extraction(grand_total=Decimal("2360"), evidence={"grand_total": "Total: Rs 23,600"})
    assert ground(d, e).grand_total is None


def test_grounding_drops_line_with_invented_qty():
    d = doc("14 x 2-inch Industrial Ball Valve (VALVE-2IN) @ Rs 1,500 = Rs 21,000")
    line = LineItem(description="2-inch Industrial Ball Valve", sku="VALVE-2IN", qty=Decimal(10),
                    unit_price=Decimal(1500), amount=Decimal(21000),
                    quote="14 x 2-inch Industrial Ball Valve (VALVE-2IN) @ Rs 1,500 = Rs 21,000")
    g = ground(d, Extraction(line_items=[line]))
    assert g.line_items == [] and g.ungrounded == ["line_items[0]"]
