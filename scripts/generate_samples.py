"""Generate a labelled test set of synthetic invoices.

Real invoices contain other companies' data, so the evaluation set is
synthetic, but deliberately messy:
- 4 different layouts (labels, column order and date formats all differ);
  the 4th, "statement", is held out: the baseline's rules never saw it
- Indian digit grouping (1,23,456.00), CGST+SGST vs IGST, INR and USD
- a third of the files are "scans": rasterised, slightly rotated, noisy, with
  no text layer (some as image-only PDFs, some as PNGs)
- a few invoices contain a vendor arithmetic error, which the pipeline must
  flag for review instead of approving
- every invoice quotes a purchase order from data/samples/purchase_orders.csv;
  planted among them: a duplicate re-bill (same vendor and invoice number, new
  file), invoices over their PO's approved amount, and an unknown PO
- harder cases: multi-page invoices (line items run onto page 2) and phone
  photos (perspective, a bigger tilt, uneven light, JPEG compression)

Every file gets a ground-truth JSON next to it in data/samples/truth/.
All company names are invented.

Run: python scripts/generate_samples.py [--n 40]
"""

from __future__ import annotations

import argparse
import io
import json
import random
from datetime import date, timedelta
from pathlib import Path

import pymupdf as fitz
from PIL import Image, ImageChops, ImageFilter
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

OUT = Path(__file__).resolve().parents[1] / "data" / "samples"

VENDORS = [
    ("Kaveri Office Supplies Pvt Ltd", "29AAKCK4471M1Z2"),
    ("Deccan Cloud Services LLP", "36AAJFD9021Q1ZK"),
    ("Saraswati Printing Works", "27ABCPS3388R1Z9"),
    ("Northwind Hardware Traders", "07AAGFN5512H1Z4"),
    ("Lotus Facility Management", "33AAECL7720B1ZT"),
    ("Brightline Software Inc.", None),
    ("Anand Logistics & Movers", "24AARFA1209C1Z1"),
    ("Greenleaf Catering Co.", "32AAPFG6634N1ZX"),
]
CUSTOMERS = ["Riverstone Analytics", "Bluepeak Labs Pvt Ltd", "Orbit Retail Ltd", "Sunrise Hospitals"]
ITEMS = [
    ("A4 copier paper (500 sheets)", 280), ("Laser toner cartridge", 3450), ("Ergonomic office chair", 8900),
    ("Cloud VM hosting - monthly", 12500), ("Annual software licence", 45000), ("On-site support visit", 2500),
    ("Printed brochures (per 100)", 1800), ("Network switch 24-port", 15999), ("Packing and transport", 4200),
    ("Lunch buffet (per plate)", 450), ("Whiteboard markers (box)", 320), ("Security audit service", 60000),
]


def inr(x: float) -> str:
    """Indian digit grouping: 1234567.5 -> 12,34,567.50"""
    whole, frac = f"{x:.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups + [tail])
    return f"{whole}.{frac}"


def usd(x: float) -> str:
    return f"{x:,.2f}"


def make_invoice(i: int, rng: random.Random, n_items: int | None = None) -> dict:
    vendor, gstin = rng.choice(VENDORS)
    currency = "USD" if gstin is None else "INR"
    inv_date = date(2026, 1, 1) + timedelta(days=rng.randrange(0, 320))
    items = []
    if n_items is None:
        picks = rng.sample(ITEMS, rng.randint(1, 5))
    else:  # long invoices: repeat items as separate lots
        picks = [(f"{d} - lot {k + 1}", p) for k, (d, p) in enumerate(rng.choices(ITEMS, k=n_items))]
    for desc, price in picks:
        qty = rng.choice([1, 1, 2, 3, 5, 10, 12, 25])
        if currency == "USD":
            price = round(price / 85, 2)
        items.append({"description": desc, "quantity": qty, "unit_price": float(price), "amount": round(qty * price, 2)})
    subtotal = round(sum(it["amount"] for it in items), 2)
    rate = rng.choice([0.05, 0.12, 0.18]) if currency == "INR" else 0.0
    tax = round(subtotal * rate, 2)
    total = round(subtotal + tax, 2)
    return {
        "vendor_name": vendor,
        "vendor_gstin": gstin,
        "invoice_number": rng.choice(["INV-2026-", "KOS/26/", "A-", "BL"]) + str(1000 + i * 7),
        "invoice_date": inv_date.isoformat(),
        "due_date": (inv_date + timedelta(days=rng.choice([15, 30, 45]))).isoformat() if rng.random() < 0.8 else None,
        "currency": currency,
        "bill_to": rng.choice(CUSTOMERS),
        "po_number": f"PO-26-{4100 + i * 3}",
        "line_items": items,
        "subtotal": subtotal,
        "tax_amount": tax,
        "total": total,
        "_tax_rate": rate,
        "_igst": rng.random() < 0.4,
    }


def draw_classic(c, inv, money):
    c.setFont("Helvetica-Bold", 18)
    c.drawString(40, 800, "TAX INVOICE")
    c.setFont("Helvetica-Bold", 12)
    c.drawString(40, 775, inv["vendor_name"])
    c.setFont("Helvetica", 10)
    if inv["vendor_gstin"]:
        c.drawString(40, 760, f"GSTIN: {inv['vendor_gstin']}")
    d = date.fromisoformat(inv["invoice_date"])
    c.drawString(350, 775, f"Invoice No: {inv['invoice_number']}")
    c.drawString(350, 760, f"Invoice Date: {d:%d/%m/%Y}")
    if inv["due_date"]:
        c.drawString(350, 745, f"Due Date: {date.fromisoformat(inv['due_date']):%d/%m/%Y}")
    c.drawString(40, 725, f"Bill To: {inv['bill_to']}")
    c.drawString(350, 725, f"PO No: {inv['po_number']}")

    def header(y):
        c.setFont("Helvetica-Bold", 10)
        for x, h in [(40, "Description"), (330, "Qty"), (390, "Rate"), (480, "Amount")]:
            c.drawString(x, y, h)
        c.setFont("Helvetica", 10)

    y = 690
    header(y)
    page = 1
    for it in inv["line_items"]:
        if y < 110:  # page full: continue the table on the next page
            c.setFont("Helvetica", 8)
            c.drawString(40, 50, f"Continued on page {page + 1}")
            c.showPage()
            page += 1
            c.setFont("Helvetica", 9)
            c.drawString(40, 800, f"{inv['vendor_name']}  |  Invoice No: {inv['invoice_number']}  |  page {page}")
            y = 770
            header(y)
        y -= 18
        c.drawString(40, y, it["description"])
        c.drawString(330, y, str(it["quantity"]))
        c.drawString(390, y, money(it["unit_price"]))
        c.drawString(480, y, money(it["amount"]))
    y -= 35
    cur = inv["currency"]
    c.drawString(350, y, f"Subtotal: {cur} {money(inv['subtotal'])}")
    pct = round(inv["_tax_rate"] * 100)
    if inv["_tax_rate"]:
        if inv["_igst"]:
            y -= 15
            c.drawString(350, y, f"IGST {pct}%: {money(inv['tax_amount'])}")
        else:
            half = inv["tax_amount"] / 2
            y -= 15
            c.drawString(350, y, f"CGST {pct / 2:g}%: {money(half)}")
            y -= 15
            c.drawString(350, y, f"SGST {pct / 2:g}%: {money(inv['tax_amount'] - half)}")
    y -= 18
    c.setFont("Helvetica-Bold", 11)
    c.drawString(350, y, f"Total: {cur} {money(inv['total'])}")


def draw_modern(c, inv, money):
    c.setFont("Helvetica-Bold", 26)
    c.drawString(40, 790, "Invoice")
    c.setFont("Helvetica", 10)
    d = date.fromisoformat(inv["invoice_date"])
    c.drawRightString(555, 800, f"Invoice # {inv['invoice_number']}")
    c.drawRightString(555, 785, f"Issued {d.day} {d:%b %Y}")
    if inv["due_date"]:
        dd = date.fromisoformat(inv["due_date"])
        c.drawRightString(555, 770, f"Payment due {dd.day} {dd:%b %Y}")
    c.drawString(40, 750, "Billed to")
    c.setFont("Helvetica-Bold", 11)
    c.drawString(40, 736, inv["bill_to"])
    c.setFont("Helvetica", 10)
    c.drawString(40, 722, f"PO {inv['po_number']}")
    y = 690
    c.setFont("Helvetica-Bold", 9)
    for x, h in [(40, "ITEM"), (300, "UNIT PRICE"), (400, "QTY"), (470, "LINE TOTAL")]:
        c.drawString(x, y, h)
    c.setFont("Helvetica", 10)
    for it in inv["line_items"]:
        y -= 20
        c.drawString(40, y, it["description"])
        c.drawString(300, y, money(it["unit_price"]))
        c.drawString(400, y, f"x{it['quantity']}")
        c.drawString(470, y, money(it["amount"]))
    y -= 40
    c.drawString(380, y, "Net amount")
    c.drawRightString(555, y, money(inv["subtotal"]))
    if inv["_tax_rate"]:
        y -= 16
        c.drawString(380, y, f"GST @ {round(inv['_tax_rate'] * 100)}%")
        c.drawRightString(555, y, money(inv["tax_amount"]))
    y -= 22
    c.setFont("Helvetica-Bold", 12)
    c.drawString(380, y, f"Amount due ({inv['currency']})")
    c.drawRightString(555, y, money(inv["total"]))
    c.setFont("Helvetica", 9)
    footer = inv["vendor_name"] + (f"  |  GST No. {inv['vendor_gstin']}" if inv["vendor_gstin"] else "")
    c.drawString(40, 60, footer)


def draw_compact(c, inv, money):
    c.setFont("Courier-Bold", 13)
    c.drawString(40, 800, inv["vendor_name"].upper())
    c.setFont("Courier", 10)
    y = 785
    if inv["vendor_gstin"]:
        c.drawString(40, y, f"GST REG {inv['vendor_gstin']}")
        y -= 14
    c.drawString(40, y, f"Bill No. {inv['invoice_number']}    Dated {inv['invoice_date']}")
    y -= 14
    if inv["due_date"]:
        c.drawString(40, y, f"Pay by {inv['due_date']}")
        y -= 14
    c.drawString(40, y, f"Customer: {inv['bill_to']}")
    y -= 14
    c.drawString(40, y, f"Order Ref {inv['po_number']}")
    y -= 24
    c.drawString(40, y, "-" * 70)
    for it in inv["line_items"]:
        y -= 14
        c.drawString(40, y, f"{it['quantity']} x {it['description']} @ {money(it['unit_price'])} = {money(it['amount'])}")
    y -= 14
    c.drawString(40, y, "-" * 70)
    y -= 16
    c.drawString(40, y, f"Taxable value      {money(inv['subtotal'])}")
    if inv["_tax_rate"]:
        y -= 14
        c.drawString(40, y, f"Tax (GST {round(inv['_tax_rate'] * 100)}%)     {money(inv['tax_amount'])}")
    y -= 16
    c.setFont("Courier-Bold", 11)
    c.drawString(40, y, f"GRAND TOTAL {inv['currency']}  {money(inv['total'])}")


def draw_statement(c, inv, money):
    """Held-out layout: the baseline's rules were NOT written for this one.
    Different labels, a serial-number and HSN column, dates written out in words."""
    c.setFont("Times-Bold", 15)
    c.drawCentredString(297, 805, inv["vendor_name"])
    c.setFont("Times-Roman", 10)
    c.drawCentredString(297, 790, "Plot 14, Industrial Development Area, Phase II")
    if inv["vendor_gstin"]:
        c.drawCentredString(297, 776, f"GSTIN/UIN {inv['vendor_gstin']}")
    d = date.fromisoformat(inv["invoice_date"])
    c.drawString(40, 745, f"Ref. {inv['invoice_number']}")
    c.drawString(40, 731, f"Date of issue: {d:%B} {d.day}, {d.year}")
    if inv["due_date"]:
        dd = date.fromisoformat(inv["due_date"])
        c.drawString(40, 717, f"Kindly remit by {dd:%B} {dd.day}, {dd.year}")
    c.drawString(330, 745, "Sold to")
    c.setFont("Times-Bold", 11)
    c.drawString(330, 731, inv["bill_to"])
    c.setFont("Times-Roman", 10)
    c.drawString(330, 717, f"Buyer's Order No. {inv['po_number']}")
    y = 680
    c.setFont("Times-Bold", 10)
    for x, h in [(40, "Sr"), (65, "Particulars"), (300, "HSN/SAC"), (370, "Qty"), (410, "Rate"), (490, "Value")]:
        c.drawString(x, y, h)
    c.setFont("Times-Roman", 10)
    for n, it in enumerate(inv["line_items"], 1):
        y -= 17
        c.drawString(40, y, str(n))
        c.drawString(65, y, it["description"])
        c.drawString(300, y, str(998300 + n * 11))
        c.drawString(370, y, f"{it['quantity']} nos")
        c.drawString(410, y, money(it["unit_price"]))
        c.drawString(490, y, money(it["amount"]))
    y -= 35
    c.drawString(330, y, "Sub Total")
    c.drawRightString(555, y, money(inv["subtotal"]))
    if inv["_tax_rate"]:
        y -= 15
        c.drawString(330, y, f"Add: Output GST {round(inv['_tax_rate'] * 100)}%")
        c.drawRightString(555, y, money(inv["tax_amount"]))
    y -= 18
    c.setFont("Times-Bold", 11)
    label = "Rs." if inv["currency"] == "INR" else inv["currency"]
    c.drawString(330, y, f"Invoice Value ({label})")
    c.drawRightString(555, y, money(inv["total"]))


LAYOUTS = {"classic": draw_classic, "modern": draw_modern, "compact": draw_compact, "statement": draw_statement}


def render_pdf(inv: dict, layout: str) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    money = inr if inv["currency"] == "INR" else usd
    LAYOUTS[layout](c, inv, money)
    c.showPage()
    c.save()
    return buf.getvalue()


def scan(pdf_bytes: bytes, rng: random.Random) -> Image.Image:
    """Make a clean PDF look like a flatbed scan: grey, slightly rotated, noisy."""
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        pix = doc[0].get_pixmap(dpi=110, colorspace=fitz.csGRAY)
        img = Image.frombytes("L", (pix.width, pix.height), pix.samples)
    img = img.rotate(rng.uniform(-1.8, 1.8), expand=True, fillcolor=235)
    img = img.filter(ImageFilter.GaussianBlur(0.6))
    noise = Image.effect_noise(img.size, 18)
    return Image.blend(img, noise, 0.08)


def _solve(a: list[list[float]], b: list[float]) -> list[float]:
    """Gaussian elimination for the 8x8 perspective system (no numpy needed)."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(m[r][col]))
        m[col], m[piv] = m[piv], m[col]
        for r in range(n):
            if r != col:
                f = m[r][col] / m[col][col]
                m[r] = [x - f * y for x, y in zip(m[r], m[col])]
    return [m[i][n] / m[i][i] for i in range(n)]


def _perspective_coeffs(dst: list[tuple], src: list[tuple]) -> list[float]:
    """PIL's PERSPECTIVE transform maps each output pixel back to an input pixel.
    Find the 8 coefficients that send the 4 dst corners to the 4 src corners."""
    a, b = [], []
    for (x, y), (u, v) in zip(dst, src):
        a.append([x, y, 1, 0, 0, 0, -x * u, -y * u]); b.append(u)
        a.append([0, 0, 0, x, y, 1, -x * v, -y * v]); b.append(v)
    return _solve(a, b)


def photo(pdf_bytes: bytes, rng: random.Random) -> Image.Image:
    """Make a clean PDF look like a phone photo of a printout on a desk:
    perspective (the phone isn't parallel to the page), a bigger tilt, a
    shadow across the page, and JPEG compression when saved."""
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        pix = doc[0].get_pixmap(dpi=120)
        page = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    w, h = page.size
    margin = int(w * 0.12)
    cw, ch = w + 2 * margin, h + 2 * margin
    j = lambda k: rng.uniform(0, k * w)  # noqa: E731
    # where the page's corners land in the photo: pushed in unevenly
    dst = [(margin + j(.05), margin + j(.03)), (cw - margin - j(.05), margin + j(.06)),
           (cw - margin - j(.02), ch - margin - j(.03)), (margin + j(.02), ch - margin - j(.02))]
    src = [(0, 0), (w, 0), (w, h), (0, h)]
    desk = (rng.randint(90, 140), rng.randint(80, 120), rng.randint(60, 100))
    img = page.transform((cw, ch), Image.PERSPECTIVE, _perspective_coeffs(dst, src), Image.BICUBIC, fillcolor=desk)
    img = img.rotate(rng.uniform(-6, 6), expand=False, fillcolor=desk, resample=Image.BICUBIC)
    # uneven light: a gradient from full brightness to ~70% across the page
    shade = Image.linear_gradient("L").rotate(rng.choice([0, 90, 180, 270])).resize(img.size)
    shade = shade.point(lambda v: 255 - int(v * 0.3))
    img = ImageChops.multiply(img, Image.merge("RGB", [shade] * 3))
    return img.filter(ImageFilter.GaussianBlur(0.8))


def write_doc(stem: str, pdf: bytes, kind: str, rng: random.Random) -> str:
    """Write one invoice in the given form. Returns the file name."""
    if kind in ("pdf", "multipage_pdf"):
        name = f"{stem}.pdf"
        (OUT / name).write_bytes(pdf)
    elif kind == "photo_jpg":
        name = f"{stem}.jpg"
        photo(pdf, rng).save(OUT / name, quality=62)
    else:
        img = scan(pdf, rng)
        if kind == "scan_png":
            name = f"{stem}.png"
            img.save(OUT / name)
        else:
            name = f"{stem}.pdf"
            png = io.BytesIO()
            img.save(png, format="PNG")
            with fitz.open() as doc:
                page = doc.new_page(width=595, height=842)
                page.insert_image(page.rect, stream=png.getvalue())
                doc.save(OUT / name)
    return name


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=40, help="ordinary invoices")
    ap.add_argument("--hard", type=int, default=4, help="multi-page invoices, and the same number of phone photos")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    rng = random.Random(args.seed)
    (OUT / "truth").mkdir(parents=True, exist_ok=True)
    for old in [*OUT.glob("inv_*"), *(OUT / "truth").glob("inv_*")]:
        old.unlink()

    # Planted problems, on separate invoices so each is measured on its own.
    planted_ids = rng.sample(range(1, args.n), 7)
    planted = dict(zip(planted_ids, ["vendor_arithmetic"] * 3 + ["over_po"] * 2 + ["unknown_po", "duplicate"]))

    invoices = []  # (index, invoice dict, layout, kind, planted)
    for i in range(args.n):
        inv = make_invoice(i, rng)
        invoices.append([i, inv, list(LAYOUTS)[i % 4],
                         rng.choices(["pdf", "scan_pdf", "scan_png"], weights=[2, 0.5, 0.5])[0], planted.get(i)])
    for k in range(args.hard):
        i = args.n + k
        invoices.append([i, make_invoice(i, rng, n_items=rng.randint(32, 45)), "classic", "multipage_pdf", None])
    for k in range(args.hard):
        i = args.n + args.hard + k
        invoices.append([i, make_invoice(i, rng), list(LAYOUTS)[k % 4], "photo_jpg", None])

    clean = [row for row in invoices[:args.n] if row[4] is None]
    pos = []
    for row in invoices:
        i, inv, layout, kind, plant = row
        if plant == "vendor_arithmetic":
            # The vendor typed the total wrong. Extraction should copy the wrong
            # number faithfully and validation should catch it.
            inv["total"] = round(inv["total"] + rng.choice([100, 1000, -50, 9]), 2)
        elif plant == "unknown_po":
            inv["po_number"] = f"PO-26-{9900 + i}"
        elif plant == "duplicate":
            # The same bill sent again later: same vendor, number, PO and amounts,
            # but a new file (different layout and form), so the file hash differs.
            original = rng.choice([r for r in clean if r[0] < i and r[3] == "pdf"])
            inv = json.loads(json.dumps(original[1]))
            row[1] = inv
            layout = row[2] = rng.choice([l for l in LAYOUTS if l != original[2]])
            row.append(original[0])
        # The approved PO amount leaves 0-10% headroom over the invoice total,
        # except for the invoices planted to go over it.
        headroom = rng.uniform(-0.20, -0.05) if plant == "over_po" else rng.uniform(0, 0.10)
        po_amount = round(inv["total"] * (1 + headroom), 2)
        if plant not in ("unknown_po", "duplicate"):
            pos.append({"po_number": inv["po_number"], "vendor_name": inv["vendor_name"],
                        "vendor_gstin": inv["vendor_gstin"] or "", "currency": inv["currency"], "amount": po_amount})

        stem = f"inv_{i:03d}_{layout}_{kind}"
        name = write_doc(stem, render_pdf(inv, layout), kind, rng)
        truth = {k: v for k, v in inv.items() if not k.startswith("_")}
        truth["_expected_status"] = "needs_review" if plant else "auto_approved"
        truth["_planted"] = plant
        truth["_layout"] = layout
        truth["_kind"] = kind
        truth["_file"] = name
        if plant == "duplicate":
            truth["_duplicate_of"] = row[5]
        (OUT / "truth" / f"{stem}.json").write_text(json.dumps(truth, indent=2))

    with open(OUT / "purchase_orders.csv", "w", newline="", encoding="utf-8") as f:
        import csv
        w = csv.DictWriter(f, fieldnames=["po_number", "vendor_name", "vendor_gstin", "currency", "amount"])
        w.writeheader()
        w.writerows(sorted(pos, key=lambda r: r["po_number"]))
    print(f"wrote {len(invoices)} invoices and {len(pos)} purchase orders to {OUT}")
    print("planted:", {i: p for i, p in sorted(planted.items())})


if __name__ == "__main__":
    main()
