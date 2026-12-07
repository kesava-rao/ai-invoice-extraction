"""Upload API: POST an invoice, get structured data and a review decision back."""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path

from fastapi import FastAPI, HTTPException, UploadFile

from .cli import get_extractor
from .loader import IMAGE_TYPES, UnsupportedFile
from .pipeline import process
from .store import Store

app = FastAPI(title="AI Invoice Extraction")
store = Store(os.environ.get("INVOICE_DB", "invoices.db"))
extractor = get_extractor(os.environ.get("INVOICE_EXTRACTOR", "claude"))


@app.post("/invoices")
async def upload(file: UploadFile):
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in {".pdf", *IMAGE_TYPES}:
        raise HTTPException(415, "upload a PDF, PNG, JPEG or WEBP")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / Path(file.filename).name
        data = await file.read()
        path.write_bytes(data)
        sha = hashlib.sha256(data).hexdigest()
        previous = store.get(sha, extractor.name)
        if previous:
            # Same file uploaded again: return the stored result, don't pay twice.
            return previous | {"duplicate": True}
        try:
            r = process(path, extractor)
        except UnsupportedFile as e:
            raise HTTPException(413, str(e))
    store.save(r)
    return r.to_dict()


@app.get("/invoices")
def list_invoices(status: str | None = None):
    return store.list(status)
