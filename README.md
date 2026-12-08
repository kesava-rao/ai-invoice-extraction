# AI Invoice Extraction Pipeline

Turns invoice PDFs and photos into structured, checked data for accounts payable. Claude reads the document, scans and phone photos included, and returns JSON constrained to a schema. Rule checks then decide whether an invoice can be **auto-approved** or must go to a **human reviewer**. The checks cover the invoice's own arithmetic, duplicate billing and the purchase order. Reviewers work in a web screen that shows the original beside editable fields, and every correction is written to an audit log.

**Stack:** Python, Claude API (Haiku 5.5 + Opus 5.5, structured outputs, native PDF and image input), Pydantic, PyMuPDF, FastAPI, SQLite, pytest

```
PDF / PNG / JPG
   │
   ▼
 load ── hash, text layer, page count
   │
   ▼
 extract ── Claude Haiku 5.5 ──valid?──yes──────────────────┐
   │              │ no / error                              │
   │              ▼                                         │
   │        Claude Opus 5.5 (second look)                   │
   ▼                                                        ▼
 validate ── qty × rate = amount, lines = subtotal, subtotal + tax = total, dates, GSTIN
   │
   ▼
 check against history ── same vendor + invoice number already received?
   │                       PO exists, same vendor and currency, not over the approved amount?
   ▼
 auto_approved │ needs_review ──► review screen ──► approved / rejected (+ audit log)
               │ failed       ──► review screen (key in by hand)
   │
   ▼
 "To pay" list (soonest due first, overdue in red) ──► mark as paid (bank UTR / cheque no.)
   │
   ▼
 bills.csv export ──► accounting software (one row per line item)
```

![Review screen: the original invoice beside the extracted fields, with the reason it was held: the purchase order would be exceeded](docs/review-screen.png)

## Why not just paste invoices into a chatbot?

A chatbot can read an invoice. Reading is the easy part, and this project uses the same kind of model for it. What a company needs is everything around the reading, so it can let the result pay real money:

| | Chatbot | This pipeline |
|---|---|---|
| **Memory** | Every chat starts fresh; it can't know a bill was already paid | Every invoice goes into a database, so duplicate bills and PO overspend are caught |
| **Company records** | Doesn't know your purchase orders | Checks each invoice against the PO book: vendor, currency, amount left |
| **Checking itself** | A misread digit goes unnoticed. It may also quietly "fix" a vendor's wrong total | Arithmetic is re-checked on every invoice. The model is told to copy, not correct. Doubts go to a human with the reason shown |
| **Consistency** | The format drifts between answers | Output is constrained to one schema, so every invoice has the same fields and types |
| **Scale** | Fine for five files | Batch or upload; clean invoices pass with no human touch |
| **Accountability** | No record of who approved what | Field-level audit log, with names, times and written reasons for overrides |
| **What happens next** | You retype the result somewhere | To-pay list by due date, payment references, CSV import into accounting software |
| **Cost** | A person's time on every file | The cheap model first, the strong one only when the rules fail; the cost of each invoice is recorded |

## Strengths

- **Measured, not demoed.** 48 labelled test invoices, including scans, phone photos, multi-page invoices and a layout the baseline never saw. Seven planted problems. The headline metric is **false approvals**, not accuracy.
- **Safe by design.** The model reads, deterministic rules judge, a human decides. Approval re-runs every check, overrides need a written reason, and anything the system can't read fails safe to a person.
- **Remembers what came before.** Duplicate bills are matched by vendor and invoice number, not by file, and PO budgets are tracked across invoices.
- **Cost-aware.** Haiku 5.5 reads first. Opus 5.5 is called only when validation fails, and when both models agree on a broken total, the reviewer is told the vendor probably made the mistake.
- **End to end.** Upload → extract → check → review → pay → export, in one small codebase with 63 tests and no API calls in the test suite.
- **Security basics covered.** Uploads are stored under their hash, server paths are never exposed, the UI never injects HTML, and CSV exports are escaped against formula injection.
- **The pattern carries over.** Extract, validate, check against your own records, human review, audit. The same design fits contracts, KYC forms, insurance claims and any other document workflow.

## Screens

| Held for review: the PO would be exceeded | Override with a written reason, recorded in the activity log |
|---|---|
| ![Needs review](docs/review-screen.png) | ![Approved with note, activity log](docs/audit-trail.png) |
| **To pay: soonest due first, overdue in red** | **Unreadable phone photo: key it in by hand** |
| ![To pay list](docs/to-pay.png) | ![Failed photo](docs/failed-photo.png) |

The screenshots were taken with the rule-based baseline (`INVOICE_EXTRACTOR=baseline`), so they run without an API key. That's why the phone photo shows as unreadable; the Claude extractors read photos and scans directly.

## Design decisions

- **Two models, escalation by rules.** Claude Haiku 5.5 reads every invoice first; it is about 40× cheaper than Opus. Its answer goes through the same validation rules the pipeline uses. Only if those fail, or the call fails, does Claude Opus 5.5 get a second look ([tiered.py](src/invoice_pipeline/tiered.py)). The rules are free, and a misread digit almost always breaks an equation, so they make a good trigger. No model is asked "are you sure?". Every call's tokens and cost are recorded, so the bill for an escalated invoice includes both calls.
- **Two reads that agree point to the vendor.** If both models read the same numbers and the maths still fails, the reviewer sees a note saying the mistake is probably printed on the invoice, not a misread.
- **No separate OCR step.** The PDF or image goes straight to Claude, which reads both the text layer and the page image. Scans and phone photos take the same path as digital PDFs.
- **Structured outputs.** `beta.messages.parse(output_format=Invoice)` constrains the reply to the Pydantic schema in [schema.py](src/invoice_pipeline/schema.py), so there's no JSON-repair code.
- **Copy, don't correct.** The prompt tells the model to copy numbers exactly as printed, even when the vendor's arithmetic is wrong. Checking the maths is the validator's job; a model that quietly "fixed" a total would hide the error from the reviewer.
- **Duplicate billing is checked by vendor and invoice number, not by file.** A re-sent bill is a new file with a new hash. [checks.py](src/invoice_pipeline/checks.py) matches on the vendor's GSTIN (or normalised name) plus the invoice number with separators removed, so `INV-2026/1000` and `inv 2026 1000` match.
- **Purchase-order matching is cumulative.** The invoice must quote a known PO, issued to the same vendor, in the same currency. The amount already billed against that PO (approved invoices only) plus this invoice must stay within the approved amount. Two invoices that each fit can still overrun the PO together.
- **Humans decide, and the decision is recorded.** The review screen ([static/review.html](src/invoice_pipeline/static/review.html)) shows the rendered pages next to the fields. Corrections are saved field by field (`line_items[2].amount: 405.9 → 409.5`) with who and when. Approval re-runs every check on the corrected data. Approving with open issues requires a written reason.
- **After approval: pay, then hand over.** The "To pay" view lists approved, unpaid invoices by due date, with overdue ones flagged. "Mark as paid" needs a payment reference (bank UTR or cheque number), which is what ties the record to the bank statement later. Paid invoices still count towards their PO and towards the duplicate check. `GET /export/bills.csv` gives one row per line item with the bill's header repeated, the shape bill-import tools such as Zoho Books and QuickBooks expect. You map the column names once in their import screen.
- **CSV injection.** Invoice text is untrusted. A vendor name like `=HYPERLINK(...)` would run as a formula when the export is opened in Excel, so text cells starting with `=`, `+`, `-` or `@` get a leading apostrophe.
- **Fail safe.** Crashes, refusals, truncated output and unreadable files become `failed` and go to a human, who can key the invoice in by hand. One bad file never stops a batch.
- **Refusal fallback where it exists.** Opus requests opt into server-side fallback (`fallbacks="default"`): a request a safety classifier declines is retried on another model inside the same call. Haiku 5.5 doesn't support it (the API returns 400), so it isn't sent there; a Haiku refusal simply escalates to Opus.
- **Upload safety.** Uploaded files are stored under their SHA-256, never under the user's filename. The same file uploaded twice returns the stored result without paying for a second extraction. The API never exposes server file paths.

## Evaluation

There are 48 synthetic invoices ([scripts/generate_samples.py](scripts/generate_samples.py)), each with a ground-truth JSON, plus a purchase-order book. Real invoices contain other companies' data, so the set is generated, but deliberately messy:

- 4 layouts with different labels, column orders and date formats (`07/02/2026`, `23 Oct 2026`, `2026-10-16`, `November 5, 2026`). The 4th layout is **held out**: the baseline's rules were never written for it.
- **10 scans** (rasterised, rotated, blurred, noisy, no text layer)
- **4 phone photos** (perspective, a tilt of up to 6°, uneven light, JPEG compression)
- **4 multi-page invoices** (32–45 line items running onto page 2, totals on the last page)
- Indian digit grouping (`1,23,456.00`), CGST+SGST vs IGST, INR and USD
- **7 planted problems** that must not be auto-approved: 3 vendor arithmetic errors, 1 duplicate re-bill (same bill in a different layout), 2 invoices over their PO and 1 unknown PO

Invoices are processed in order into a fresh database, as in a real batch, so the duplicate and PO checks see what came before.

The safety metric is **false approvals**: invoices auto-approved even though the extraction was wrong. That is money paid on bad data with no human in the loop.

### Rule-based baseline (measured)

`python scripts/evaluate.py --extractor baseline`. These are regular expressions over the text layer, written while looking at the first three layouts.

| Subset | Files | Field accuracy | Fully correct | Failed (to human) | Auto-approved |
|---|---|---|---|---|---|
| Digital, known layout | 22 | 100.0% | 100.0% | 0 | 19 |
| Multi-page (known layout) | 4 | 100.0% | 100.0% | 0 | 4 |
| Digital, **new** layout | 8 | 0.0% | 0.0% | 8 | 0 |
| Scans | 10 | 0.0% | 0.0% | 10 | 0 |
| Phone photos | 4 | 0.0% | 0.0% | 4 | 0 |
| **All** | 48 | 54.2% | 54.2% | 22 | 23 |

Planted problems not auto-approved: 7/7. False approvals: 0. Clean invoices auto-approved: 23/41.

The rules are perfect on the layouts they were written for and useless on anything else: 22 of 48 invoices fall back to manual entry. The checks still keep it safe, with 0 false approvals. One caveat: the duplicate re-bill happens to be in the held-out layout, so the baseline "caught" it by failing to read it, not through the duplicate check. The duplicate check itself is covered by tests.

### Claude: tiered vs single model

**Not run yet:** it needs an `ANTHROPIC_API_KEY` and costs money. Each command prints the same tables plus escalation rate, cost per invoice and latency:

```bash
export ANTHROPIC_API_KEY=...
python scripts/evaluate.py --extractor tiered   # Haiku first, Opus on failure (the default)
python scripts/evaluate.py --extractor haiku    # Haiku only
python scripts/evaluate.py --extractor opus     # Opus only
```

| Extractor | Fully correct | False approvals | Planted caught | Escalated | Cost / invoice |
|---|---|---|---|---|---|
| tiered | _pending_ | | | | |
| haiku | _pending_ | | | | |
| opus | _pending_ | | | | |

The question this answers: does the tiered setup match Opus on false approvals at close to Haiku's cost?

## Run it

```bash
python -m venv .venv && .venv/Scripts/pip install -r requirements.txt
.venv/Scripts/python scripts/generate_samples.py   # 48 labelled invoices + purchase_orders.csv
.venv/Scripts/python -m pytest -q                  # 63 tests, no API calls

# batch: results in out/ (SQLite, invoices.csv, line_items.csv, results.jsonl)
PYTHONPATH=src python -m invoice_pipeline.cli data/samples --extractor tiered \
    --po data/samples/purchase_orders.csv --out out

# review screen at http://127.0.0.1:8000
INVOICE_PO_CSV=data/samples/purchase_orders.csv uvicorn invoice_pipeline.api:app --app-dir src
# INVOICE_EXTRACTOR=baseline runs it without an API key
```

| Endpoint | |
|---|---|
| `POST /invoices` | upload a PDF or image; returns the data, the decision and the reasons |
| `GET /invoices?status=needs_review` | the review queue |
| `GET /invoices/{id}/page/{n}` | page *n* rendered as PNG |
| `POST /invoices/{id}/review` | `{decision, reviewer, invoice?, note?}` |
| `GET /invoices/{id}/audit` | every change a reviewer made |
| `GET /payables` | approved and unpaid, soonest due first |
| `POST /invoices/{id}/paid` | `{reviewer, payment_ref, paid_on?}`: approved → paid |
| `GET /export/bills.csv` | approved and paid bills for accounting software (`?include_paid=false` for unpaid only) |

## Tests

There are 63 tests, and none of them call the API: Claude is replaced by a fake client. They cover:

- **Validation:** every rule and the rounding tolerance.
- **Baseline:** each known layout, multi-page invoices, and safe failure on scans and photos.
- **Claude requests:** the exact request sent (PDF, PNG and JPEG blocks, effort, thinking, fallback only on Opus), refusals and truncated output.
- **Escalation:** when it happens and when it doesn't, cost across both calls, the "both models agree" note, and both tiers failing.
- **Duplicate and PO checks:** separator-insensitive numbers, vendor keys, cumulative PO billing, and that rejected invoices don't count.
- **Review workflow:** the field-level audit, notes required for overrides, no double review, and keying in failed invoices.
- **After approval:** payment only from approved, required payment reference, the to-pay ordering and overdue flag, and the CSV export including formula escaping.
- **HTTP API:** end to end.

## Limits and what I'd do next

- **Synthetic data.** Stamps, handwriting, crumpled paper and real vendor quirks aren't covered. The next step is a small set of real, anonymised invoices.
- **The Claude numbers are pending** until the eval runs with an API key.
- **Two-way match only.** Real accounts payable also checks goods received (three-way match). That needs a goods-receipt table.
- **Single process.** The duplicate check and the save are not one transaction. With several workers, two copies of a bill arriving at the same moment could both pass. Postgres with a unique constraint on (vendor, invoice number) would close that gap.
- **No login on the review screen.** The reviewer types their name. A real deployment needs authentication so the audit log can be trusted.
- **Batch API.** Invoices that don't need an instant answer could go through the Message Batches API at half the price.
