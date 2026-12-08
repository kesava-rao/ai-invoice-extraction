"""Accounting and fraud checks that need context beyond the invoice itself.

validate.py asks "is this invoice consistent with itself?". This module asks
"is it consistent with what we already know?":

- Duplicate billing: the same vendor sends the same invoice number again, as a
  new file (re-scanned, re-exported, or deliberately re-sent). The file hash is
  different, so file-level dedup can't see it. One of the most common
  accounts-payable losses.
- Purchase-order matching: the invoice must quote a PO we issued, to the same
  vendor, in the same currency, and must not push the amount billed against
  that PO over what was approved.
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from pathlib import Path

from .schema import Invoice
from .validate import TOL


def vendor_key(inv: Invoice | dict) -> str:
    """GSTIN identifies a vendor exactly. Without one, fall back to the name."""
    d = inv if isinstance(inv, dict) else inv.model_dump()
    if d.get("vendor_gstin"):
        return d["vendor_gstin"].strip().upper()
    return "name:" + " ".join(re.sub(r"[^a-z0-9 ]", "", (d.get("vendor_name") or "").lower()).split())


def norm_number(s: str | None) -> str:
    """INV-2026-1000, INV/2026/1000 and inv 2026 1000 are the same invoice number."""
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


@dataclass
class PurchaseOrder:
    po_number: str
    vendor_name: str
    vendor_gstin: str | None
    currency: str
    amount: float  # approved amount, tax included


class PoBook:
    def __init__(self, orders: list[PurchaseOrder], require_po: bool = True):
        self.orders = {norm_number(o.po_number): o for o in orders}
        self.require_po = require_po

    @classmethod
    def from_csv(cls, path: str | Path, require_po: bool = True) -> "PoBook":
        with open(path, newline="", encoding="utf-8") as f:
            orders = [
                PurchaseOrder(r["po_number"], r["vendor_name"], r["vendor_gstin"] or None, r["currency"],
                              float(r["amount"]))
                for r in csv.DictReader(f)
            ]
        return cls(orders, require_po)

    def check(self, inv: Invoice, already_billed: float) -> list[str]:
        if not inv.po_number:
            return ["no purchase order number on the invoice"] if self.require_po else []
        po = self.orders.get(norm_number(inv.po_number))
        if po is None:
            return [f"PO {inv.po_number} is not in the purchase order book"]
        issues = []
        po_vendor = vendor_key({"vendor_gstin": po.vendor_gstin, "vendor_name": po.vendor_name})
        if po_vendor != vendor_key(inv):
            issues.append(f"PO {po.po_number} was issued to {po.vendor_name}, not {inv.vendor_name}")
        if po.currency != inv.currency:
            issues.append(f"PO {po.po_number} is in {po.currency} but the invoice is in {inv.currency}")
        billed = round(already_billed + inv.total, 2)
        if billed > po.amount + TOL:
            issues.append(
                f"PO {po.po_number} approved {po.amount:.2f}; with this invoice {billed:.2f} would be billed "
                f"({billed - po.amount:.2f} over)"
            )
        return issues


class Checks:
    """Runs the context checks against what the store already holds."""

    def __init__(self, store, po_book: PoBook | None = None):
        self.store = store
        self.po_book = po_book

    def run(self, inv: Invoice, sha256: str) -> list[str]:
        issues = []
        prev = self.store.find_same_invoice(vendor_key(inv), norm_number(inv.invoice_number), exclude_sha=sha256)
        if prev:
            issues.append(
                f"possible duplicate: {inv.vendor_name} invoice {inv.invoice_number} was already received "
                f"as {prev['file']} (record #{prev['id']}, {prev['status']})"
            )
        if self.po_book:
            billed = self.store.billed_against_po(norm_number(inv.po_number), exclude_sha=sha256) if inv.po_number else 0.0
            issues += self.po_book.check(inv, billed)
        return issues
