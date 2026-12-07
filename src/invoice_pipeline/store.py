"""Persist results in SQLite and export CSVs for accounting tools."""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path

from .pipeline import Result

SCHEMA = """
CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY,
    sha256 TEXT NOT NULL,
    extractor TEXT NOT NULL,
    file TEXT NOT NULL,
    status TEXT NOT NULL,
    data TEXT,
    issues TEXT NOT NULL,
    cost_usd REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (sha256, extractor)
);
"""


class Store:
    def __init__(self, path: str | Path = "invoices.db"):
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.execute(SCHEMA)

    def get(self, sha256: str, extractor: str) -> dict | None:
        """Look up a file by content hash, so the same invoice uploaded twice is
        processed (and paid for) once."""
        rows = self._rows("WHERE sha256=? AND extractor=?", (sha256, extractor))
        return rows[0] if rows else None

    def save(self, r: Result) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO invoices (sha256, extractor, file, status, data, issues, cost_usd) "
            "VALUES (?,?,?,?,?,?,?)",
            (r.sha256, r.extractor, r.file, r.status, json.dumps(r.invoice), json.dumps(r.issues), r.cost_usd),
        )
        self.conn.commit()

    def list(self, status: str | None = None) -> list[dict]:
        return self._rows("WHERE status=?", (status,)) if status else self._rows("", ())

    def _rows(self, where: str, params: tuple) -> list[dict]:
        q = f"SELECT id, file, extractor, status, data, issues, cost_usd FROM invoices {where} ORDER BY id"
        rows = self.conn.execute(q, params)
        return [
            {"id": i, "file": f, "extractor": e, "status": s, "invoice": json.loads(d) if d else None,
             "issues": json.loads(iss), "cost_usd": c}
            for i, f, e, s, d, iss, c in rows
        ]


def export_csv(results: list[Result], out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    head = ["file", "status", "vendor_name", "vendor_gstin", "invoice_number", "invoice_date", "due_date",
            "currency", "bill_to", "subtotal", "tax_amount", "total", "issues"]
    with open(out_dir / "invoices.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(head)
        for r in results:
            inv = r.invoice or {}
            w.writerow([r.file, r.status] + [inv.get(k) for k in head[2:-1]] + ["; ".join(r.issues)])
    with open(out_dir / "line_items.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["file", "invoice_number", "description", "quantity", "unit_price", "amount"])
        for r in results:
            for it in (r.invoice or {}).get("line_items", []):
                w.writerow([r.file, r.invoice["invoice_number"], it["description"], it["quantity"],
                            it["unit_price"], it["amount"]])
