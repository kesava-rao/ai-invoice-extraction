import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from invoice_pipeline import extract_claude  # noqa: E402
from invoice_pipeline.extract_baseline import BaselineExtractor  # noqa: E402
from invoice_pipeline.loader import UnsupportedFile, load  # noqa: E402
from invoice_pipeline.pipeline import process  # noqa: E402
from invoice_pipeline.schema import Invoice, LineItem  # noqa: E402
from invoice_pipeline.validate import validate  # noqa: E402

SAMPLES = ROOT / "data" / "samples"


def make_invoice(**over) -> Invoice:
    base = dict(
        vendor_name="Kaveri Office Supplies Pvt Ltd", vendor_gstin="29AAKCK4471M1Z2", invoice_number="INV-1",
        invoice_date="2026-11-01", due_date="2026-11-30", currency="INR", bill_to="Riverstone Analytics",
        line_items=[LineItem(description="Toner", quantity=2, unit_price=1500, amount=3000),
                    LineItem(description="Paper", quantity=10, unit_price=280, amount=2800)],
        subtotal=5800, tax_amount=1044, total=6844,
    )
    return Invoice(**(base | over))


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

def _sample(pattern):
    files = sorted(SAMPLES.glob(pattern))
    if not files:
        pytest.skip("run scripts/generate_samples.py first")
    return files[0]


@pytest.mark.parametrize("layout", ["classic", "modern", "compact"])
def test_baseline_reads_known_layouts(layout):
    f = _sample(f"inv_*_{layout}_pdf.pdf")
    truth = json.loads((SAMPLES / "truth" / f"{f.stem}.json").read_text())
    inv = BaselineExtractor().extract(load(f))
    assert inv.invoice_number == truth["invoice_number"]
    assert inv.invoice_date == truth["invoice_date"]
    assert abs(inv.total - truth["total"]) < 0.02
    assert len(inv.line_items) == len(truth["line_items"])


def test_scans_have_no_text_layer_and_baseline_fails_safely():
    r = process(_sample("inv_*_scan_*"), BaselineExtractor())
    assert r.status == "failed"  # goes to a human, never auto-approved


def test_unsupported_file_type(tmp_path):
    p = tmp_path / "invoice.docx"
    p.write_bytes(b"x")
    with pytest.raises(UnsupportedFile):
        load(p)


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
    assert process(_sample("inv_*.pdf"), FakeExtractor(make_invoice())).status == "auto_approved"


def test_pipeline_routes_bad_maths_to_review():
    r = process(_sample("inv_*.pdf"), FakeExtractor(make_invoice(total=1)))
    assert r.status == "needs_review" and r.issues


def test_pipeline_survives_extractor_crash():
    r = process(_sample("inv_*.pdf"), FakeExtractor(RuntimeError("API down")))
    assert r.status == "failed" and "API down" in r.issues[0]


# --- Claude extractor, with a fake client (no network, no cost) -------------------

class FakeMessages:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


def fake_client(stop_reason="end_turn", parsed=None):
    resp = SimpleNamespace(
        stop_reason=stop_reason, stop_details=None, parsed_output=parsed,
        usage=SimpleNamespace(input_tokens=2000, output_tokens=500), model="claude-opus-5-5",
    )
    msgs = FakeMessages(resp)
    return SimpleNamespace(beta=SimpleNamespace(messages=msgs)), msgs


def test_claude_request_shape_for_pdf_and_image():
    client, msgs = fake_client(parsed=make_invoice())
    ex = extract_claude.ClaudeExtractor(client=client)
    res = ex.extract(load(_sample("inv_*.pdf")))
    call = msgs.calls[0]
    assert call["model"] == "claude-opus-5-5"
    assert call["output_format"] is Invoice
    assert call["messages"][0]["content"][0]["type"] == "document"
    assert res.cost_usd == pytest.approx((2000 * 4 + 500 * 20) / 1e6)

    ex.extract(load(_sample("inv_*.png")))
    block = msgs.calls[1]["messages"][0]["content"][0]
    assert block["type"] == "image" and block["source"]["media_type"] == "image/png"


def test_claude_refusal_is_reported_not_parsed():
    client, _ = fake_client(stop_reason="refusal")
    r = process(_sample("inv_*.pdf"), extract_claude.ClaudeExtractor(client=client))
    assert r.status == "failed" and "ExtractionRefused" in r.issues[0]


def test_claude_truncated_output_fails():
    client, _ = fake_client(stop_reason="max_tokens")
    r = process(_sample("inv_*.pdf"), extract_claude.ClaudeExtractor(client=client))
    assert r.status == "failed"


# --- HTTP API ---------------------------------------------------------------------

def test_api_upload_and_duplicate(tmp_path, monkeypatch):
    monkeypatch.setenv("INVOICE_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("INVOICE_EXTRACTOR", "baseline")
    import importlib

    from fastapi.testclient import TestClient

    from invoice_pipeline import api
    importlib.reload(api)
    c = TestClient(api.app)
    f = _sample("inv_*_classic_pdf.pdf")
    r1 = c.post("/invoices", files={"file": (f.name, f.read_bytes(), "application/pdf")}).json()
    r2 = c.post("/invoices", files={"file": (f.name, f.read_bytes(), "application/pdf")}).json()
    assert r1["status"] == "auto_approved"
    assert r2["duplicate"] is True and r2["invoice"]["invoice_number"] == r1["invoice"]["invoice_number"]
    assert len(c.get("/invoices").json()) == 1
    assert c.post("/invoices", files={"file": ("a.txt", b"hi", "text/plain")}).status_code == 415
