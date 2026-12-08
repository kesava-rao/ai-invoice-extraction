"""Rule-based baseline: regular expressions over the PDF text layer.

This is what invoice parsing looked like before LLMs, and it is here to be
measured against. The rules were written while looking at the three sample
layouts, so on those layouts it does well. It cannot read scans (no text layer),
and every new vendor layout would need new rules.
"""

from __future__ import annotations

import re
from datetime import datetime

from .loader import Document
from .schema import Invoice, LineItem

NUM = r"([\d,]+\.\d{2})"
GSTIN = re.compile(r"\b(\d{2}[A-Z]{5}\d{4}[A-Z]\d[A-Z][0-9A-Z])\b")
DATE = r"(\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2} [A-Za-z]{3,9} \d{4})"
DATE_FORMATS =("%d/%m/%Y", "%Y-%m-%d", "%d %b %Y", "%d %B %Y", "%d-%m-%Y")


class BaselineFailed(ValueError):
    pass


def _num(s: str) -> float:
    return float(s.replace(",", ""))


def _date(s: str | None) -> str | None:
    if not s:
        return None
    s = s.strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def _find(pattern: str, text: str, flags=re.I) -> str | None:
    m = re.search(pattern, text, flags)
    return m.group(1).strip() if m else None


def _vendor(lines: list[str]) -> str | None:
    for line in lines:
        if "|" in line and "GST" in line:  # footer style: "Name | GST No. ..."
            return line.split("|")[0].strip()
    for i, line in enumerate(lines):
        if line.strip().upper() in {"TAX INVOICE", "INVOICE"}:
            continue
        if re.match(r"(invoice|bill|gst|issued|payment)", line, re.I):
            continue
        # "Kaveri Office Supplies Pvt Ltd Invoice No: ..." -> cut at the label
        return re.split(r"\s+Invoice No", line)[0].strip()
    return None


def _line_items(lines: list[str]) -> list[LineItem]:
    items = []
    patterns = [
        # classic: description qty rate amount
        (re.compile(rf"^(.+?)\s+(\d+)\s+{NUM}\s+{NUM}$"), ("d", "q", "p", "a")),
        # modern: description price xqty amount
        (re.compile(rf"^(.+?)\s+{NUM}\s+x(\d+)\s+{NUM}$"), ("d", "p", "q", "a")),
        # compact: qty x description @ price = amount
        (re.compile(rf"^(\d+)\s+x\s+(.+?)\s+@\s+{NUM}\s+=\s+{NUM}$"), ("q", "d", "p", "a")),
    ]
    for line in lines:
        for rx, order in patterns:
            m = rx.match(line.strip())
            if m:
                f = dict(zip(order, m.groups()))
                items.append(LineItem(description=f["d"], quantity=float(f["q"]), unit_price=_num(f["p"]), amount=_num(f["a"])))
                break
    return items


def extract(doc: Document) -> Invoice:
    if doc.is_scanned:
        raise BaselineFailed("no text layer (scanned document)")
    text = doc.text
    lines = [l for l in text.splitlines() if l.strip()]

    tax_parts = re.findall(rf"(?:CGST|SGST|IGST)[^:\n]*:\s*{NUM}", text) or re.findall(
        rf"(?:GST\s*@\s*\d+%|Tax \(GST \d+%\))\s+{NUM}", text
    )
    fields = {
        "vendor_name": _vendor(lines),
        "vendor_gstin": _find(GSTIN.pattern, text, 0),
        "invoice_number": _find(r"(?:Invoice\s*No:|Invoice\s*#|Bill No\.)\s*([A-Z0-9/\-]+)", text),
        "invoice_date": _date(_find(rf"(?:Invoice Date:|Issued|Dated)\s*{DATE}", text)),
        "due_date": _date(_find(rf"(?:Due Date:|Payment due|Pay by)\s*{DATE}", text)),
        "currency": "USD" if re.search(r"\bUSD\b", text) else "INR",
        "bill_to": _find(r"(?:Bill To:|Customer:)\s*(.+)", text) or _find(r"Billed to\s*\n(.+)", text),
        # one label per known layout: "PO No: X", "PO X", "Order Ref X"
        "po_number": _find(r"(?:PO No:|\bPO\b|Order Ref)\s*([A-Z0-9][A-Z0-9/\-]+)", text, 0),
        "subtotal": _find(rf"(?:Subtotal:\s*\w*|Net amount|Taxable value)\s*{NUM}", text),
        "total": _find(rf"(?:\bTotal:\s*\w*|Amount due \(\w+\)|GRAND TOTAL \w+)\s*{NUM}", text),
    }
    required = ["vendor_name", "invoice_number", "invoice_date", "subtotal", "total"]
    missing = [k for k in required if not fields[k]]
    if missing:
        raise BaselineFailed(f"could not find: {', '.join(missing)}")

    if fields["bill_to"]:  # classic layout prints "Bill To: X ... PO No: Y" on one line
        fields["bill_to"] = re.split(r"\s+PO No:", fields["bill_to"])[0].strip()
    fields["subtotal"] = _num(fields["subtotal"])
    fields["total"] = _num(fields["total"])
    fields["tax_amount"] = round(sum(_num(t) for t in tax_parts), 2)
    return Invoice(line_items=_line_items(lines), **fields)


class BaselineExtractor:
    name = "baseline"

    def extract(self, doc: Document) -> Invoice:
        return extract(doc)
