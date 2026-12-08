"""Validation, the regex baseline, the loader and the pipeline's decisions."""

import json

import pytest
from conftest import SAMPLES, make_invoice, sample

from invoice_pipeline.extract_baseline import BaselineExtractor
from invoice_pipeline.loader import UnsupportedFile, load
from invoice_pipeline.pipeline import process
from invoice_pipeline.schema import LineItem
from invoice_pipeline.validate import validate

# --- validation -------------------------------------------------------------


def test_clean_invoice_has_no_issues():
    assert validate(make_invoice()) == []


@pytest.mark.parametrize("over, expect", [
    ({"total": 6900}, "but total is 6900.00"),
    ({"subtotal": 5000, "total": 6044}, "line items add up to 5800.00"),
    ({"line_items": [LineItem(description="X", quantity=3, unit_price=100, amount=250)], "subtotal": 250,
      "total": 1294}, "3 x 100.00 != 250.00"),
    ({"invoice_date": "05/11/2026"}, "not a valid YYYY-MM-DD"),
    ({"due_date": "2026-10-01"}, "due date is before invoice date"),
    ({"currency": "RUPEES"}, "unexpected currency"),
    ({"vendor_gstin": "12345"}, "does not match the GSTIN format"),
    ({"vendor_gstin": None}, "GST charged but no vendor GSTIN"),
    ({"line_items": []}, "no line items"),
])
def test_validation_catches(over, expect):
    issues = validate(make_invoice(**over))
    assert any(expect in i for i in issues), issues


def test_one_paisa_rounding_is_tolerated():
    assert validate(make_invoice(tax_amount=1044.01, total=6844.01)) == []


# --- baseline on the generated samples ----------------------------------------

def _truth(f):
    return json.loads((SAMPLES / "truth" / f"{f.stem}.json").read_text())


@pytest.mark.parametrize("layout", ["classic", "modern", "compact"])
def test_baseline_reads_known_layouts(layout):
    f = sample(f"inv_*_{layout}_pdf.pdf")
    truth = _truth(f)
    inv = BaselineExtractor().extract(load(f))
    assert inv.invoice_number == truth["invoice_number"]
    assert inv.invoice_date == truth["invoice_date"]
    assert inv.po_number == truth["po_number"]
    assert inv.bill_to == truth["bill_to"]
    assert abs(inv.total - truth["total"]) < 0.02
    assert len(inv.line_items) == len(truth["line_items"])


def test_multipage_invoice_reads_lines_from_every_page():
    f = sample("inv_*_multipage_pdf.pdf")
    doc = load(f)
    assert doc.pages >= 2
    inv = BaselineExtractor().extract(doc)
    assert len(inv.line_items) == len(_truth(f)["line_items"])


def test_scans_and_photos_have_no_text_layer_and_baseline_fails_safely():
    for pattern in ("inv_*_scan_*", "inv_*_photo_jpg.jpg"):
        f = sample(pattern)
        assert load(f).is_scanned
        assert process(f, BaselineExtractor()).status == "failed"  # goes to a human, never auto-approved


def test_unsupported_file_type(tmp_path):
    p = tmp_path / "invoice.docx"
    p.write_bytes(b"x")
    with pytest.raises(UnsupportedFile):
        load(p)


def test_sample_set_is_consistent():
    """Every truth file points at a real file, and the PO book covers every
    invoice except the ones planted to miss it."""
    truths = [json.loads(p.read_text()) for p in (SAMPLES / "truth").glob("*.json")]
    if not truths:
        pytest.skip("run scripts/generate_samples.py first")
    pos = (SAMPLES / "purchase_orders.csv").read_text()
    for t in truths:
        assert (SAMPLES / t["_file"]).exists()
        in_book = t["po_number"] in pos
        assert in_book == (t["_planted"] != "unknown_po"), t["_file"]


# --- pipeline decisions ---------------------------------------------------------

class FakeExtractor:
    name = "fake"

    def __init__(self, result):
        self.result = result

    def extract(self, doc):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def test_pipeline_auto_approves_consistent_invoice():
    assert process(sample("inv_*.pdf"), FakeExtractor(make_invoice())).status == "auto_approved"


def test_pipeline_routes_bad_maths_to_review():
    r = process(sample("inv_*.pdf"), FakeExtractor(make_invoice(total=1)))
    assert r.status == "needs_review" and r.issues


def test_pipeline_survives_extractor_crash():
    r = process(sample("inv_*.pdf"), FakeExtractor(RuntimeError("API down")))
    assert r.status == "failed" and "API down" in r.issues[0]
