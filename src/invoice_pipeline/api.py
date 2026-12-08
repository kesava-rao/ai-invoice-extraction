"""HTTP API and review screen.

POST /invoices                upload a PDF or image, get data and a decision back
GET  /invoices?status=...     list (the review queue is status=needs_review)
GET  /invoices/{id}           one invoice
GET  /invoices/{id}/file      the original file
GET  /invoices/{id}/page/{n}  page n as a PNG, shown beside the fields
POST /invoices/{id}/review    approve or reject, with corrections
GET  /invoices/{id}/audit     every change a reviewer made
POST /invoices/{id}/paid      record the payment (approved -> paid)
GET  /payables                approved and unpaid, soonest due first
GET  /export/bills.csv        approved (and paid) bills for accounting software
GET  /                        the review screen

Run: uvicorn invoice_pipeline.api:app --app-dir src
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pymupdf as fitz
from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse, Response
from pydantic import BaseModel, ValidationError

from .checks import Checks, PoBook
from .cli import get_extractor
from .loader import IMAGE_TYPES, MAX_BYTES, UnsupportedFile
from .pipeline import process
from .store import BILLED, PAYABLE, ReviewError, Store, bills_csv
from .validate import validate

STATIC = Path(__file__).parent / "static"
UPLOADS = Path(os.environ.get("INVOICE_UPLOADS", "uploads"))
UPLOADS.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="AI Invoice Extraction")
store = Store(os.environ.get("INVOICE_DB", "invoices.db"))
extractor = get_extractor(os.environ.get("INVOICE_EXTRACTOR", "tiered"))
po_csv = os.environ.get("INVOICE_PO_CSV")
checks = Checks(store, PoBook.from_csv(po_csv) if po_csv else None)


@app.post("/invoices")
async def upload(file: UploadFile):
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in {".pdf", *IMAGE_TYPES}:
        raise HTTPException(415, "upload a PDF, PNG, JPEG or WEBP")
    data = await file.read()
    if len(data) > MAX_BYTES:
        raise HTTPException(413, f"file is over the {MAX_BYTES} byte limit")
    sha = hashlib.sha256(data).hexdigest()
    previous = store.get(sha, extractor.name)
    if previous:
        # The exact same file again: return the stored result, don't pay twice.
        return public(previous) | {"duplicate_file": True}
    # Files are stored under their hash: no user-controlled path ever touches the disk.
    path = UPLOADS / f"{sha}{suffix}"
    path.write_bytes(data)
    try:
        r = process(path, extractor, checks)
    except UnsupportedFile as e:
        raise HTTPException(415, str(e))
    r.file = Path(file.filename).name
    invoice_id = store.save(r, stored_path=str(path))
    return public(store.get_id(invoice_id))


def public(row: dict) -> dict:
    """What clients see: no server file paths, plus how many pages to show."""
    path = row.pop("stored_path", None)
    pages = 0
    if path and Path(path).exists():
        if path.lower().endswith(".pdf"):
            with fitz.open(path) as pdf:
                pages = pdf.page_count
        else:
            pages = 1
    return row | {"pages": pages}


@app.get("/invoices")
def list_invoices(status: str | None = None):
    return [public(r) for r in store.list(status)]


def _row(invoice_id: int) -> dict:
    row = store.get_id(invoice_id)
    if row is None:
        raise HTTPException(404, "no such invoice")
    return row


def _stored(invoice_id: int) -> Path:
    path = _row(invoice_id)["stored_path"]
    if not path or not Path(path).exists():
        raise HTTPException(404, "original file not kept")
    return Path(path)


@app.get("/invoices/{invoice_id}")
def get_invoice(invoice_id: int):
    return public(_row(invoice_id))


@app.get("/invoices/{invoice_id}/file")
def get_file(invoice_id: int):
    return FileResponse(_stored(invoice_id))


@app.get("/invoices/{invoice_id}/page/{n}")
def get_page(invoice_id: int, n: int):
    """Render one page as PNG, so the review screen works in any browser
    without a PDF plugin. Images are converted to PNG as they are."""
    path = _stored(invoice_id)
    with fitz.open(path) as doc:  # PyMuPDF opens images as one-page documents
        if not 1 <= n <= doc.page_count:
            raise HTTPException(404, "no such page")
        png = doc[n - 1].get_pixmap(dpi=110).tobytes("png")
    return Response(png, media_type="image/png")


class ReviewIn(BaseModel):
    decision: str  # approve | reject
    reviewer: str
    invoice: dict | None = None  # corrected fields; omit to keep the extracted data
    note: str = ""


@app.post("/invoices/{invoice_id}/review")
def review(invoice_id: int, body: ReviewIn):
    _row(invoice_id)
    try:
        return public(store.review(invoice_id, body.decision, body.reviewer, body.invoice, body.note,
                                   recheck=lambda inv, sha: validate(inv) + checks.run(inv, sha)))
    except ValidationError as e:
        raise HTTPException(422, e.errors(include_url=False, include_context=False))
    except ReviewError as e:
        raise HTTPException(409, str(e))


@app.get("/invoices/{invoice_id}/audit")
def audit(invoice_id: int):
    _row(invoice_id)
    return store.audit(invoice_id)


class PaidIn(BaseModel):
    reviewer: str
    payment_ref: str  # bank UTR or cheque number
    paid_on: str | None = None  # YYYY-MM-DD, default today


@app.post("/invoices/{invoice_id}/paid")
def mark_paid(invoice_id: int, body: PaidIn):
    _row(invoice_id)
    try:
        return public(store.mark_paid(invoice_id, body.reviewer, body.payment_ref, body.paid_on))
    except ReviewError as e:
        raise HTTPException(409, str(e))


@app.get("/payables")
def payables():
    return [public(r) for r in store.payables()]


@app.get("/export/bills.csv")
def export_bills(include_paid: bool = True):
    statuses = BILLED if include_paid else PAYABLE
    rows = [r for r in store.list() if r["status"] in statuses]
    return PlainTextResponse(bills_csv(rows), media_type="text/csv",
                             headers={"Content-Disposition": 'attachment; filename="bills.csv"'})


@app.get("/")
def review_screen():
    return FileResponse(STATIC / "review.html")
