"""Duplicate and PO checks, the review workflow and audit log, and the HTTP API."""

import importlib

import pytest
from conftest import make_invoice, sample

from invoice_pipeline.checks import Checks, PoBook, PurchaseOrder, norm_number, vendor_key
from invoice_pipeline.pipeline import Result, process
from invoice_pipeline.store import ReviewError, Store, flatten

PNG_MAGIC = bytes([0x89]) + b"PNG"


def po(amount=10000, **over):
    base = dict(po_number="PO-1", vendor_name="Kaveri Office Supplies Pvt Ltd", vendor_gstin="29AAKCK4471M1Z2",
                currency="INR", amount=amount)
    return PurchaseOrder(**(base | over))


def saved(store, inv, sha, status="auto_approved", file="a.pdf"):
    return store.save(Result(file=file, sha256=sha, extractor="x", status=status, invoice=inv.model_dump()))


@pytest.fixture
def store():
    return Store(":memory:")


# --- keys ------------------------------------------------------------------------

def test_invoice_numbers_match_despite_separators():
    assert norm_number("INV-2026/1000") == norm_number("inv 2026 1000") == "INV20261000"


def test_vendor_key_prefers_gstin_and_falls_back_to_name():
    assert vendor_key(make_invoice()) == "29AAKCK4471M1Z2"
    assert vendor_key(make_invoice(vendor_gstin=None, vendor_name="Brightline  Software, Inc.")) == \
        "name:brightline software inc"


# --- duplicates ------------------------------------------------------------------

def test_duplicate_invoice_in_a_new_file_is_flagged(store):
    saved(store, make_invoice(), "sha1")
    issues = Checks(store).run(make_invoice(invoice_number="inv/1"), "sha2")
    assert len(issues) == 1 and "possible duplicate" in issues[0] and "a.pdf" in issues[0]


def test_same_number_from_another_vendor_is_not_a_duplicate(store):
    saved(store, make_invoice(), "sha1")
    other = make_invoice(vendor_gstin="36AAJFD9021Q1ZK", vendor_name="Deccan Cloud Services LLP")
    assert Checks(store).run(other, "sha2") == []


def test_rejected_invoice_does_not_block_a_resubmission(store):
    saved(store, make_invoice(), "sha1", status="rejected")
    assert Checks(store).run(make_invoice(), "sha2") == []


# --- purchase orders --------------------------------------------------------------

def test_po_within_amount_passes(store):
    assert Checks(store, PoBook([po()])).run(make_invoice(), "s") == []


@pytest.mark.parametrize("book, inv, expect", [
    ([po(amount=5000)], make_invoice(), "1844.00 over"),
    ([], make_invoice(), "not in the purchase order book"),
    ([po(vendor_gstin="07AAGFN5512H1Z4", vendor_name="Northwind")], make_invoice(), "was issued to Northwind"),
    ([po(currency="USD")], make_invoice(), "is in USD"),
    ([po()], make_invoice(po_number=None), "no purchase order number"),
])
def test_po_problems(store, book, inv, expect):
    issues = Checks(store, PoBook(book)).run(inv, "s")
    assert any(expect in i for i in issues), issues


def test_po_amount_is_cumulative_across_invoices(store):
    """Two invoices that each fit the PO, but not together."""
    book = PoBook([po(amount=10000)])
    saved(store, make_invoice(invoice_number="A"), "sha1")
    issues = Checks(store, book).run(make_invoice(invoice_number="B"), "sha2")
    assert any("would be billed" in i for i in issues)


def test_po_not_required_when_configured(store):
    assert Checks(store, PoBook([], require_po=False)).run(make_invoice(po_number=None), "s") == []


def test_po_book_reads_generated_csv():
    book = PoBook.from_csv(sample("purchase_orders.csv"))
    assert len(book.orders) > 10


def test_duplicate_is_caught_end_to_end_with_baseline(store):
    """The pipeline with checks: the second copy of a bill goes to review."""
    from invoice_pipeline.extract_baseline import BaselineExtractor
    f = sample("inv_*_classic_pdf.pdf")
    checks = Checks(store)
    first = process(f, BaselineExtractor(), checks)
    assert first.status == "auto_approved"
    first.sha256 = "pretend-this-is-a-rescan"
    store.save(first)
    again = process(f, BaselineExtractor(), checks)
    assert again.status == "needs_review" and "possible duplicate" in again.issues[0]


# --- review and audit -------------------------------------------------------------

def test_flatten():
    flat = flatten(make_invoice().model_dump())
    assert flat["total"] == 6844 and flat["line_items[1].amount"] == 2800 and flat["line_items.count"] == 2


def test_correction_is_audited_field_by_field(store):
    i = saved(store, make_invoice(total=6900), "s", status="needs_review")
    row = store.review(i, "approve", "asha", make_invoice().model_dump())
    assert row["status"] == "approved" and row["issues"] == [] and row["reviewed_by"] == "asha"
    log = store.audit(i)
    assert [(a["action"], a["field"], a["old_value"], a["new_value"]) for a in log] == [
        ("edit", "total", "6900.0", "6844.0"), ("approved", None, None, None)]


def test_approving_with_open_issues_needs_a_note(store):
    i = saved(store, make_invoice(total=6900), "s", status="needs_review")
    with pytest.raises(ReviewError, match="needs a note"):
        store.review(i, "approve", "asha")
    row = store.review(i, "approve", "asha", note="vendor confirmed by phone; paying 6900")
    assert row["status"] == "approved" and store.audit(i)[-1]["note"].startswith("vendor confirmed")


def test_cannot_review_twice_or_without_a_name(store):
    i = saved(store, make_invoice(), "s", status="needs_review")
    with pytest.raises(ReviewError, match="reviewer"):
        store.review(i, "approve", " ")
    store.review(i, "reject", "asha", note="not ours")
    with pytest.raises(ReviewError, match="already rejected"):
        store.review(i, "approve", "asha")


def test_failed_extraction_can_be_keyed_in_by_hand(store):
    i = store.save(Result(file="scan.png", sha256="s", extractor="x", status="failed", issues=["no text"]))
    with pytest.raises(ReviewError, match="nothing to approve"):
        store.review(i, "approve", "asha")
    row = store.review(i, "approve", "asha", make_invoice().model_dump())
    assert row["invoice"]["total"] == 6844
    assert sum(a["action"] == "edit" for a in store.audit(i)) > 10  # every field was entered


def test_approval_counts_toward_po_and_rejection_does_not(store):
    book = PoBook([po(amount=10000)])
    i = saved(store, make_invoice(invoice_number="A"), "sha1", status="needs_review")
    assert Checks(store, book).run(make_invoice(invoice_number="B"), "sha2") == []
    store.review(i, "approve", "asha")
    assert Checks(store, book).run(make_invoice(invoice_number="B"), "sha2") != []


# --- HTTP API ----------------------------------------------------------------------

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("INVOICE_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("INVOICE_UPLOADS", str(tmp_path / "uploads"))
    monkeypatch.setenv("INVOICE_EXTRACTOR", "baseline")
    monkeypatch.setenv("INVOICE_PO_CSV", str(sample("purchase_orders.csv")))
    from fastapi.testclient import TestClient

    from invoice_pipeline import api
    importlib.reload(api)
    return TestClient(api.app)


def upload(c, f):
    return c.post("/invoices", files={"file": (f.name, f.read_bytes(), "application/octet-stream")})


def test_api_upload_and_same_file_twice(client):
    f = sample("inv_000_classic_pdf.pdf")
    r1 = upload(client, f).json()
    r2 = upload(client, f).json()
    assert r1["status"] == "auto_approved" and r1["file"] == f.name
    assert r2["duplicate_file"] is True and r2["id"] == r1["id"]
    assert len(client.get("/invoices").json()) == 1
    assert client.get(f"/invoices/{r1['id']}/file").content == f.read_bytes()
    assert "stored_path" not in r1 and r1["pages"] == 1
    page = client.get(f"/invoices/{r1['id']}/page/1")
    assert page.headers["content-type"] == "image/png" and page.content[:4] == PNG_MAGIC
    assert client.get(f"/invoices/{r1['id']}/page/2").status_code == 404
    assert client.post("/invoices", files={"file": ("a.txt", b"hi", "text/plain")}).status_code == 415


def test_api_review_flow(client):
    r = upload(client, sample("inv_*_photo_jpg.jpg")).json()
    assert r["status"] == "failed" and r["pages"] == 1
    assert client.get(f"/invoices/{r['id']}/page/1").status_code == 200
    assert [x["id"] for x in client.get("/invoices?status=failed").json()] == [r["id"]]

    bad = client.post(f"/invoices/{r['id']}/review", json={"decision": "approve", "reviewer": "asha"})
    assert bad.status_code == 409
    malformed = client.post(f"/invoices/{r['id']}/review",
                            json={"decision": "approve", "reviewer": "asha", "invoice": {"total": "lots"}})
    assert malformed.status_code == 422

    inv = make_invoice(po_number=None).model_dump()
    ok = client.post(f"/invoices/{r['id']}/review",
                     json={"decision": "approve", "reviewer": "asha", "invoice": inv, "note": "PO missing, ok'd by finance"})
    assert ok.status_code == 200 and ok.json()["status"] == "approved"
    assert "no purchase order number" in ok.json()["issues"][0]  # re-checked against the PO book
    assert client.get(f"/invoices/{r['id']}/audit").json()[-1]["action"] == "approved"


def test_review_screen_is_served(client):
    page = client.get("/")
    assert page.status_code == 200 and "Invoice review" in page.text


def test_unknown_invoice_is_404(client):
    assert client.get("/invoices/999").status_code == 404
    assert client.post("/invoices/999/review", json={"decision": "approve", "reviewer": "a"}).status_code == 404


# --- after approval: payments and export -------------------------------------------

def test_mark_paid_only_after_approval(store):
    pending = saved(store, make_invoice(), "s1", status="needs_review")
    with pytest.raises(ReviewError, match="only approved"):
        store.mark_paid(pending, "asha", "UTR123")
    ok = saved(store, make_invoice(invoice_number="B"), "s2")
    with pytest.raises(ReviewError, match="payment reference"):
        store.mark_paid(ok, "asha", "  ")
    with pytest.raises(ReviewError, match="YYYY-MM-DD"):
        store.mark_paid(ok, "asha", "UTR123", paid_on="17/10/2026")
    row = store.mark_paid(ok, "asha", "UTR123", paid_on="2026-10-15")
    assert (row["status"], row["paid_on"], row["payment_ref"]) == ("paid", "2026-10-15", "UTR123")
    assert store.audit(ok)[-1]["action"] == "paid"
    with pytest.raises(ReviewError, match="only approved"):
        store.mark_paid(ok, "asha", "UTR999")  # can't pay twice


def test_paid_invoices_still_count_against_po_and_as_duplicates(store):
    i = saved(store, make_invoice(invoice_number="A"), "sha1")
    store.mark_paid(i, "asha", "UTR1")
    issues = Checks(store, PoBook([po(amount=10000)])).run(make_invoice(invoice_number="A"), "sha2")
    assert any("possible duplicate" in x for x in issues) and any("would be billed" in x for x in issues)


def test_payables_soonest_due_first_overdue_flagged(store):
    from datetime import date
    saved(store, make_invoice(invoice_number="LATER", due_date="2026-12-30"), "a")
    saved(store, make_invoice(invoice_number="NODUE", due_date=None), "b")
    saved(store, make_invoice(invoice_number="LATE", due_date="2026-11-30"), "c", status="approved")
    saved(store, make_invoice(invoice_number="PENDING", due_date="2026-11-01"), "d", status="needs_review")
    paid = saved(store, make_invoice(invoice_number="PAID", due_date="2026-11-02"), "e")
    store.mark_paid(paid, "asha", "UTR1")
    rows = store.payables(today=date(2026, 12, 7))
    assert [r["invoice"]["invoice_number"] for r in rows] == ["LATE", "LATER", "NODUE"]
    assert rows[0]["overdue"] and rows[0]["days_to_due"] == -7
    assert not rows[1]["overdue"] and rows[2]["days_to_due"] is None


def test_bills_csv_one_row_per_line_and_formula_safe(store):
    import csv
    import io

    from invoice_pipeline.store import BILL_COLUMNS, bills_csv
    saved(store, make_invoice(vendor_name="=HYPERLINK(\"http://x\")"), "a")
    out = list(csv.reader(io.StringIO(bills_csv(store.list()))))
    assert out[0] == BILL_COLUMNS and len(out) == 3  # header + 2 line items
    row = dict(zip(out[0], out[1]))
    assert row["Vendor Name"].startswith("'=")  # neutralised, not a live formula
    assert row["Item Description"] == "Toner" and row["Total"] == "6844.0" and row["Approved By"] == "auto"


def test_api_payables_pay_and_export(client):
    r = upload(client, sample("inv_000_classic_pdf.pdf")).json()
    assert r["status"] == "auto_approved"
    assert [x["id"] for x in client.get("/payables").json()] == [r["id"]]

    assert client.post(f"/invoices/{r['id']}/paid", json={"reviewer": "asha", "payment_ref": ""}).status_code == 409
    paid = client.post(f"/invoices/{r['id']}/paid", json={"reviewer": "asha", "payment_ref": "UTR42"}).json()
    assert paid["status"] == "paid" and paid["payment_ref"] == "UTR42"
    assert client.get("/payables").json() == []

    export = client.get("/export/bills.csv")
    assert export.headers["content-type"].startswith("text/csv")
    assert "UTR42" in export.text and r["invoice"]["invoice_number"] in export.text
    assert "UTR42" not in client.get("/export/bills.csv?include_paid=false").text
