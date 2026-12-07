"""Business-rule checks on an extracted invoice.

Extraction (by Claude or by rules) can be wrong, and so can the vendor's own
arithmetic. Nothing is auto-approved unless the numbers agree with each other.
Every issue is a short sentence a human reviewer can act on.
"""

from __future__ import annotations

import re
from datetime import date

from .schema import Invoice

TOL = 0.02  # rounding tolerance in currency units (CGST/SGST halves can differ by a paisa)
CURRENCIES = {"INR", "USD", "EUR", "GBP", "AED", "SGD"}
GSTIN = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z]\d[A-Z][0-9A-Z]$")


def _iso(s: str | None) -> date | None:
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


def validate(inv: Invoice) -> list[str]:
    issues: list[str] = []

    if not inv.line_items:
        issues.append("no line items found")
    for i, it in enumerate(inv.line_items, 1):
        if abs(it.quantity * it.unit_price - it.amount) > TOL:
            issues.append(f"line {i}: {it.quantity:g} x {it.unit_price:.2f} != {it.amount:.2f}")
        if it.amount < 0 or it.quantity <= 0:
            issues.append(f"line {i}: non-positive quantity or amount")

    if inv.line_items:
        lines_sum = round(sum(it.amount for it in inv.line_items), 2)
        if abs(lines_sum - inv.subtotal) > TOL:
            issues.append(f"line items add up to {lines_sum:.2f} but subtotal is {inv.subtotal:.2f}")
    if abs(inv.subtotal + inv.tax_amount - inv.total) > TOL:
        issues.append(
            f"subtotal {inv.subtotal:.2f} + tax {inv.tax_amount:.2f} = "
            f"{inv.subtotal + inv.tax_amount:.2f} but total is {inv.total:.2f}"
        )
    if inv.total <= 0:
        issues.append("total is zero or negative")

    d = _iso(inv.invoice_date)
    if d is None:
        issues.append(f"invoice date {inv.invoice_date!r} is not a valid YYYY-MM-DD date")
    due = _iso(inv.due_date)
    if inv.due_date and due is None:
        issues.append(f"due date {inv.due_date!r} is not a valid YYYY-MM-DD date")
    if d and due and due < d:
        issues.append("due date is before invoice date")

    if inv.currency not in CURRENCIES:
        issues.append(f"unexpected currency {inv.currency!r}")
    if inv.vendor_gstin and not GSTIN.match(inv.vendor_gstin):
        issues.append(f"GSTIN {inv.vendor_gstin!r} does not match the GSTIN format")
    if inv.currency == "INR" and inv.tax_amount > 0 and not inv.vendor_gstin:
        issues.append("GST charged but no vendor GSTIN found")

    return issues
