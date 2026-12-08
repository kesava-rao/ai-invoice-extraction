"""SQLite storage: invoices, the reviewer's audit trail, payments and CSV export.

Every change a reviewer makes is written to the audit table field by field
(old value, new value, who, when, why). Accountants need to show later why an
invoice was paid for an amount different from what the model read.
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from datetime import date
from pathlib import Path

from .checks import norm_number, vendor_key
from .pipeline import Result
from .schema import Invoice
from .validate import validate

SCHEMA = """
CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY,
    sha256 TEXT NOT NULL,
    extractor TEXT NOT NULL,
    file TEXT NOT NULL,
    stored_path TEXT,
    status TEXT NOT NULL,
    data TEXT,
    issues TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '[]',
    attempts TEXT NOT NULL DEFAULT '[]',
    cost_usd REAL NOT NULL DEFAULT 0,
    vendor_key TEXT,
    invoice_number_norm TEXT,
    po_number_norm TEXT,
    total REAL,
    reviewed_by TEXT,
    reviewed_at TEXT,
    paid_on TEXT,
    payment_ref TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (sha256, extractor)
);
CREATE INDEX IF NOT EXISTS ix_vendor_number ON invoices (vendor_key, invoice_number_norm);
CREATE INDEX IF NOT EXISTS ix_po ON invoices (po_number_norm);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id),
    at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    reviewer TEXT NOT NULL,
    action TEXT NOT NULL,      -- edit | approved | rejected | paid
    field TEXT,                -- e.g. total, line_items[2].amount
    old_value TEXT,
    new_value TEXT,
    note TEXT
);
"""

# Statuses that mean "we have committed to paying this" (or already paid).
PAYABLE = ("auto_approved", "approved")
BILLED = (*PAYABLE, "paid")
DECISIONS = {"approve": "approved", "reject": "rejected"}
FINAL = ("approved", "rejected", "paid")
# Columns added after the first version: old databases get them on open.
MIGRATIONS = {"paid_on": "TEXT", "payment_ref": "TEXT"}


class ReviewError(ValueError):
    pass


def _keys(inv: dict | None) -> tuple:
    if not inv:
        return None, None, None, None
    po = norm_number(inv.get("po_number")) or None
    return vendor_key(inv), norm_number(inv.get("invoice_number")), po, inv.get("total")


def flatten(inv: dict | None) -> dict[str, object]:
    """{"total": 10, "line_items": [{"amount": 5}]} -> {"total": 10, "line_items[0].amount": 5}"""
    out: dict[str, object] = {}
    for k, v in (inv or {}).items():
        if k == "line_items":
            out["line_items.count"] = len(v)
            for i, item in enumerate(v):
                for f, x in item.items():
                    out[f"line_items[{i}].{f}"] = x
        else:
            out[k] = v
    return out


class Store:
    def __init__(self, path: str | Path = "invoices.db"):
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.executescript(SCHEMA)
        have = {r[1] for r in self.conn.execute("PRAGMA table_info(invoices)")}
        for col, kind in MIGRATIONS.items():
            if col not in have:
                self.conn.execute(f"ALTER TABLE invoices ADD COLUMN {col} {kind}")

    # --- writing ---------------------------------------------------------------

    def save(self, r: Result, stored_path: str | None = None) -> int:
        cur = self.conn.execute(
            "INSERT OR REPLACE INTO invoices (sha256, extractor, file, stored_path, status, data, issues, notes, "
            "attempts, cost_usd, vendor_key, invoice_number_norm, po_number_norm, total) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (r.sha256, r.extractor, r.file, stored_path, r.status, json.dumps(r.invoice), json.dumps(r.issues),
             json.dumps(r.notes), json.dumps(r.attempts), r.cost_usd, *_keys(r.invoice)),
        )
        self.conn.commit()
        return cur.lastrowid

    def review(self, invoice_id: int, decision: str, reviewer: str, invoice: dict | None = None,
               note: str = "", recheck=None) -> dict:
        """Record a human decision. `invoice` is the reviewer's corrected data; each
        changed field becomes one audit row. `recheck(invoice, sha256)` re-runs the
        checks on corrected data (default: validation only)."""
        row = self.get_id(invoice_id)
        if row is None:
            raise KeyError(invoice_id)
        if decision not in DECISIONS:
            raise ReviewError(f"decision must be one of {sorted(DECISIONS)}")
        if not reviewer.strip():
            raise ReviewError("reviewer name is required")
        if row["status"] in FINAL:
            raise ReviewError(f"invoice #{invoice_id} was already {row['status']}")

        data = row["invoice"]
        remaining: list[str] = row["issues"]
        if invoice is not None:
            data = Invoice(**invoice).model_dump()  # reject malformed corrections
        if data is not None:
            # Always re-check what is about to be approved: never trust the issue
            # list stored at upload time (the PO may have been billed since).
            remaining = (recheck or (lambda inv, _sha: validate(inv)))(Invoice(**data), row["sha256"])
        if decision == "approve":
            if data is None:
                raise ReviewError("nothing to approve: enter the invoice fields first")
            if remaining and not note.strip():
                raise ReviewError("approving with open issues needs a note explaining why: " + "; ".join(remaining))

        old, new = flatten(row["invoice"]), flatten(data)
        audit = [
            (invoice_id, reviewer, "edit", f, json.dumps(old.get(f)), json.dumps(new.get(f)), None)
            for f in sorted(set(old) | set(new), key=str) if old.get(f) != new.get(f)
        ]
        audit.append((invoice_id, reviewer, DECISIONS[decision], None, None, None, note or None))
        with self.conn:
            self.conn.executemany(
                "INSERT INTO audit (invoice_id, reviewer, action, field, old_value, new_value, note) "
                "VALUES (?,?,?,?,?,?,?)", audit)
            self.conn.execute(
                "UPDATE invoices SET status=?, data=?, issues=?, vendor_key=?, invoice_number_norm=?, "
                "po_number_norm=?, total=?, reviewed_by=?, reviewed_at=CURRENT_TIMESTAMP WHERE id=?",
                (DECISIONS[decision], json.dumps(data), json.dumps(remaining), *_keys(data), reviewer, invoice_id),
            )
        return self.get_id(invoice_id)

    def mark_paid(self, invoice_id: int, reviewer: str, payment_ref: str, paid_on: str | None = None) -> dict:
        """approved -> paid. The payment reference (bank UTR, cheque number) is
        what ties this record to the bank statement later."""
        row = self.get_id(invoice_id)
        if row is None:
            raise KeyError(invoice_id)
        if row["status"] not in PAYABLE:
            raise ReviewError(f"only approved invoices can be paid; #{invoice_id} is {row['status']}")
        if not reviewer.strip():
            raise ReviewError("reviewer name is required")
        if not payment_ref.strip():
            raise ReviewError("payment reference is required (bank UTR or cheque number)")
        paid_on = paid_on or date.today().isoformat()
        try:
            date.fromisoformat(paid_on)
        except ValueError:
            raise ReviewError(f"paid_on {paid_on!r} is not a YYYY-MM-DD date") from None
        with self.conn:
            self.conn.execute(
                "INSERT INTO audit (invoice_id, reviewer, action, note) VALUES (?,?,?,?)",
                (invoice_id, reviewer, "paid", f"{payment_ref.strip()} on {paid_on}"))
            self.conn.execute("UPDATE invoices SET status='paid', paid_on=?, payment_ref=? WHERE id=?",
                              (paid_on, payment_ref.strip(), invoice_id))
        return self.get_id(invoice_id)

    def payables(self, today: date | None = None) -> list[dict]:
        """Approved, not yet paid, soonest due first. Invoices without a due date
        go last; overdue ones are flagged."""
        today = today or date.today()
        rows = self._rows(f"WHERE status IN ({','.join('?' * len(PAYABLE))})", PAYABLE)
        for r in rows:
            due = (r["invoice"] or {}).get("due_date")
            try:
                r["days_to_due"] = (date.fromisoformat(due) - today).days if due else None
            except ValueError:
                r["days_to_due"] = None
            r["overdue"] = r["days_to_due"] is not None and r["days_to_due"] < 0
        return sorted(rows, key=lambda r: (r["days_to_due"] is None, r["days_to_due"] or 0, r["id"]))

    # --- reading ---------------------------------------------------------------

    def get(self, sha256: str, extractor: str) -> dict | None:
        """Look up a file by content hash, so the same file uploaded twice is
        processed (and paid for) once."""
        rows = self._rows("WHERE sha256=? AND extractor=?", (sha256, extractor))
        return rows[0] if rows else None

    def get_id(self, invoice_id: int) -> dict | None:
        rows = self._rows("WHERE id=?", (invoice_id,))
        return rows[0] if rows else None

    def list(self, status: str | None = None) -> list[dict]:
        return self._rows("WHERE status=?", (status,)) if status else self._rows("", ())

    def find_same_invoice(self, vkey: str, number: str, exclude_sha: str) -> dict | None:
        """Same vendor and invoice number, different file. Rejected records don't count."""
        rows = self._rows(
            "WHERE vendor_key=? AND invoice_number_norm=? AND sha256<>? AND status NOT IN ('rejected','failed')",
            (vkey, number, exclude_sha))
        return rows[0] if rows else None

    def billed_against_po(self, po_norm: str, exclude_sha: str) -> float:
        q = (f"SELECT COALESCE(SUM(total), 0) FROM invoices WHERE po_number_norm=? AND sha256<>? "
             f"AND status IN ({','.join('?' * len(BILLED))})")
        return float(self.conn.execute(q, (po_norm, exclude_sha, *BILLED)).fetchone()[0])

    def audit(self, invoice_id: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT at, reviewer, action, field, old_value, new_value, note FROM audit WHERE invoice_id=? ORDER BY id",
            (invoice_id,))
        return [dict(zip(("at", "reviewer", "action", "field", "old_value", "new_value", "note"), r)) for r in rows]

    def _rows(self, where: str, params: tuple) -> list[dict]:
        q = (f"SELECT id, sha256, file, extractor, status, data, issues, notes, attempts, cost_usd, stored_path, "
             f"reviewed_by, reviewed_at, paid_on, payment_ref, created_at FROM invoices {where} ORDER BY id")
        return [
            {"id": i, "sha256": sha, "file": f, "extractor": e, "status": s, "invoice": json.loads(d) if d else None,
             "issues": json.loads(iss), "notes": json.loads(n), "attempts": json.loads(a), "cost_usd": c,
             "stored_path": sp, "reviewed_by": rb, "reviewed_at": ra, "paid_on": po, "payment_ref": pr, "created_at": ca}
            for i, sha, f, e, s, d, iss, n, a, c, sp, rb, ra, po, pr, ca in self.conn.execute(q, params)
        ]


def export_csv(results: list[Result], out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    head = ["file", "status", "vendor_name", "vendor_gstin", "invoice_number", "invoice_date", "due_date",
            "currency", "bill_to", "po_number", "subtotal", "tax_amount", "total", "cost_usd", "models", "issues"]
    with open(out_dir / "invoices.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(head)
        for r in results:
            inv = r.invoice or {}
            models = " > ".join(a["model"] for a in r.attempts)
            w.writerow([r.file, r.status] + [inv.get(k) for k in head[2:-3]]
                       + [f"{r.cost_usd:.6f}", models, "; ".join(r.issues)])
    with open(out_dir / "line_items.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["file", "invoice_number", "description", "quantity", "unit_price", "amount"])
        for r in results:
            for it in (r.invoice or {}).get("line_items", []):
                w.writerow([r.file, r.invoice["invoice_number"], it["description"], it["quantity"],
                            it["unit_price"], it["amount"]])


# --- export for accounting software -------------------------------------------

BILL_COLUMNS = ["Bill Number", "Bill Date", "Due Date", "Vendor Name", "Vendor GSTIN", "PO Number", "Currency",
                "Item Description", "Quantity", "Rate", "Item Amount", "Subtotal", "Tax Amount", "Total",
                "Status", "Approved By", "Paid On", "Payment Reference", "Source File"]


def _cell(v):
    """Text from an invoice is untrusted. A vendor name like =HYPERLINK(...)
    would run as a formula when the CSV is opened in Excel (CSV injection), so
    text starting with = + - @ gets a leading apostrophe. Numbers are left alone."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def bills_csv(rows: list[dict]) -> str:
    """One row per line item, with the bill's header fields repeated on every
    row: the shape bill-import tools (Zoho Books, QuickBooks, Tally via Excel)
    expect. Columns are mapped to the tool's names in its import screen."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(BILL_COLUMNS)
    for r in rows:
        inv = r["invoice"] or {}
        head = [inv.get("invoice_number"), inv.get("invoice_date"), inv.get("due_date"), inv.get("vendor_name"),
                inv.get("vendor_gstin"), inv.get("po_number"), inv.get("currency")]
        tail = [inv.get("subtotal"), inv.get("tax_amount"), inv.get("total"), r["status"],
                r["reviewed_by"] or "auto", r["paid_on"], r["payment_ref"], r["file"]]
        for it in inv.get("line_items") or [{}]:
            line = [it.get("description"), it.get("quantity"), it.get("unit_price"), it.get("amount")]
            w.writerow([_cell(v) for v in head + line + tail])
    return buf.getvalue()
