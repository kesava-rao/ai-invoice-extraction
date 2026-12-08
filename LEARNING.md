# Learning notes: AI Invoice Extraction

Read this before an interview. Each section is a question you may be asked. File links point at the code that answers it.

## 1. Walk me through what happens to one invoice

[pipeline.py](src/invoice_pipeline/pipeline.py) `process()`:

1. **load** ([loader.py](src/invoice_pipeline/loader.py)): read the bytes, compute the SHA-256 hash, and get the text layer with PyMuPDF. If there's almost no text, it's a scan or a photo.
2. **extract**: by default `TieredExtractor` ([tiered.py](src/invoice_pipeline/tiered.py)), which sends the file to Haiku and, if needed, to Opus. All extractors return the same `Invoice` Pydantic model.
3. **validate** ([validate.py](src/invoice_pipeline/validate.py)): checks the invoice against itself (the maths, dates, GSTIN).
4. **check against history** ([checks.py](src/invoice_pipeline/checks.py)): duplicate billing, and the purchase order.
5. **decide**: no issues means `auto_approved`, any issue means `needs_review`, and an exception means `failed`.
6. **store** ([store.py](src/invoice_pipeline/store.py)): saved in SQLite. A reviewer later sets `approved` or `rejected`.

## 2. Why use an LLM instead of regex or a template tool?

I measured it. The regex baseline gets 100% on the 3 layouts I wrote rules for (multi-page included), and 0% on a 4th layout it never saw, on every scan and on every photo. 22 of 48 invoices fall back to manual entry. Each new vendor means new rules. An LLM reads layouts it has never seen, because it understands what "Amount due" or "Invoice Value" means, not where the text sits on the page.

## 3. Why two models? How does escalation work?

Cost. Haiku 5.5 costs $0.10/$0.50 per million tokens (input/output), and Opus 5.5 costs $4/$20, so Haiku is 40× cheaper. Most invoices are easy, so Haiku reads everything first.

The trigger for escalation is **my own validation rules**, not the model's confidence:
- Haiku's answer passes validation → done, one cheap call.
- It fails validation, the call errors, or Haiku refuses → Opus reads the same file.

Why rules as the trigger? They're free, deterministic, and they catch the mistakes that cost money. A misread digit almost always breaks quantity × rate = amount or subtotal + tax = total.

**Trade-off to mention:** an invoice with a real vendor error always escalates, because the maths fails whatever the model reads. That's an Opus call on something a human will see anyway. I accept it, because the second read tells the reviewer something useful (next question).

## 4. What does "both models agree" mean?

If Haiku and Opus read the **same numbers** ([`same_numbers()`](src/invoice_pipeline/tiered.py)) and the maths still fails, two independent reads agree, so the error is almost certainly printed on the invoice. The reviewer gets a note saying so. They know to call the vendor rather than squint at the scan.

## 5. How do you make sure the LLM returns valid JSON?

**Structured outputs.** `client.beta.messages.parse(..., output_format=Invoice)` sends the Pydantic schema to the API. Generation is constrained to match it, and the SDK returns a validated `Invoice` as `response.parsed_output`. There's no "reply in JSON" in the prompt and no JSON-repair code.

Other request settings ([extract_claude.py](src/invoice_pipeline/extract_claude.py)):
- `thinking={"type": "adaptive"}`: the model decides how much to think.
- `output_config={"effort": ...}`: `low` for Haiku, `high` for Opus. Set explicitly, so a change in the API default can't silently change my numbers.
- `max_tokens=16000`: thinking counts toward it. A truncated answer is treated as a failure, never half-parsed.

## 6. Valid JSON can still be wrong. How do you catch wrong values?

The model can misread a digit, and the vendor can make a mistake. So I never trust a single number. I check that the numbers agree with each other:
- quantity × rate = amount for every line
- the lines add up to the subtotal
- subtotal + tax = total, within 2 paise (CGST/SGST halves round)
- real dates, and the due date isn't before the invoice date
- the GSTIN format is valid, and there's no GST charged without a GSTIN

## 7. Why "copy numbers exactly, even if wrong"?

Three test invoices have a wrong printed total. If the model "helpfully" corrected it, validation would pass. We'd pay an amount the vendor never billed, with no record of the discrepancy. **The model reads, the rules judge, a human decides.**

## 8. How do you catch duplicate invoices?

Two layers:
1. **Same file again:** the SHA-256 hash matches, so the stored result is returned. No second extraction, no second payment.
2. **Same bill, new file** (rescanned, re-exported, or sent again on purpose): the hash is different. So [checks.py](src/invoice_pipeline/checks.py) looks for the same **vendor + invoice number**:
   - vendor = GSTIN if printed (unique per business), else the name, lower-cased with punctuation removed
   - invoice number with separators stripped: `INV-2026/1000` = `inv 2026 1000`
   - rejected and failed records don't count, so a rejected bill can be resubmitted correctly

Duplicate payments are one of the most common accounts-payable losses, accidental or fraud.

## 9. What is purchase-order matching?

A company raises a purchase order (PO) before buying: "we approve up to ₹50,000 from vendor X". The invoice must quote it. [`PoBook.check()`](src/invoice_pipeline/checks.py) checks that:
- the PO exists
- it was issued to the **same vendor**
- it is in the **same currency**
- the amount **already billed against it, plus this invoice**, stays within the approved amount. It is cumulative: two invoices of ₹30,000 against a ₹50,000 PO pass one at a time but not together.

Only `approved` / `auto_approved` invoices count as billed. Pending ones don't, because they may be rejected.

Real AP systems do a **three-way match**: PO + goods receipt + invoice. I do the two-way part. Goods receipts would be the next table.

## 10. Walk me through the review screen

`GET /` serves [review.html](src/invoice_pipeline/static/review.html), plain JS with no framework.
- **Top bar:** the reviewer's name (entered once and remembered), Upload, and Export bills (CSV).
- **Left:** queues with counts (Needs review, Failed, To pay, Paid, All), a search box, and the invoice list.
- **Middle:** the original, page by page, with zoom. PDFs are rendered to PNG on the server (`/invoices/{id}/page/{n}`), so it works in any browser without a PDF plugin.
- **Right:** a header with vendor, total and status; why it was held (or "All checks passed"); editable fields and line items; a totals box that re-checks the arithmetic **live** as you edit; the activity log.
- **Action bar** pinned to the bottom of the panel, so buttons are always in the same place. What it shows depends on the status: note + Reject / Approve for invoices to review, payment reference + Mark as paid for approved ones, a summary for paid or rejected ones.

The live arithmetic check in the browser is only a convenience. The server re-runs every check on approve, because the browser can't be trusted.

On approve, [`Store.review()`](src/invoice_pipeline/store.py):
1. Validates the corrected data with Pydantic (bad input → 422).
2. **Re-runs every check** on the corrected data. It doesn't trust the issue list from upload time, because the PO may have been billed since.
3. If issues remain, it requires a **note** explaining the override.
4. Writes one **audit row per changed field** (`line_items[2].amount: 405.9 → 409.5`, who, when), then the decision row, in one transaction.

A failed invoice (unreadable scan) can be keyed in by hand on the same screen.

Security points:
- Uploads are saved as `<sha256>.<ext>`, so a filename like `../../x` never touches the disk.
- The API never returns server file paths.
- The UI sets text with `textContent`, never `innerHTML`, so a vendor name can't inject script.

## 10b. What happens after approval?

The data goes to three places ([store.py](src/invoice_pipeline/store.py), [api.py](src/invoice_pipeline/api.py)):

1. **"To pay" list** (`GET /payables`, `Store.payables()`): approved and not yet paid, sorted by due date. Overdue invoices are flagged; ones with no due date go last. Why by due date? Pay late and you get penalties and an angry vendor. Pay early and the cash leaves sooner than it has to.
2. **Mark as paid** (`POST /invoices/{id}/paid`, `Store.mark_paid()`):
   - Only from `approved` / `auto_approved`. You can't pay a pending, rejected or already-paid invoice.
   - A **payment reference** is required: the bank UTR or cheque number. That's how an accountant later matches this record to a line on the bank statement (bank reconciliation).
   - The audit log records who paid, when and with which reference.
   - Paid invoices **still count** in the duplicate and PO checks. A bill that was already paid is the most important duplicate to catch.
3. **Export** (`GET /export/bills.csv`, `bills_csv()`): one row per **line item**, with the bill's details repeated on each row. Accounting software (Zoho Books, QuickBooks) imports bills in that shape; you map the column names once in its import screen.

**Security point to mention: CSV injection.** If a vendor name is `=HYPERLINK("http://evil")`, Excel runs it as a formula when the accountant opens the export. So every text cell starting with `=`, `+`, `-` or `@` gets an apostrophe in front, which makes Excel show it as plain text. Numbers are left alone, so negative amounts still work.

**Schema migration:** the payment columns were added after the first version. `Store.__init__` checks `PRAGMA table_info` and runs `ALTER TABLE ... ADD COLUMN` for anything missing, so an old database keeps working.

**Status lifecycle:** `needs_review | failed → approved | rejected`, `auto_approved | approved → paid`. Approved, rejected and paid are final for the review step.

## 11. What if the API fails or refuses?

- **Network or API errors:** the SDK retries 429 and 5xx twice. If Haiku still fails, escalate to Opus. If Opus also fails, the invoice is `failed` and the batch continues.
- **`stop_reason == "refusal"`:** raised as `ExtractionRefused`, never parsed. Opus requests also opt into **server-side fallback** (`fallbacks="default"` + beta header), so a declined request is retried on another model inside the same call. Haiku 5.5 doesn't support fallback (400), so it's only sent for Opus. The test `test_fallback_only_requested_where_supported` checks this.
- **Failed calls still cost money:** `ExtractionError` carries the attempts, so their tokens are counted in the cost.

## 12. How would you control cost at scale?

- Tiering (done): most invoices cost Haiku prices.
- Hash dedup (done): never pay twice for the same file.
- Tune `effort` per tier against the eval: lower it only if false approvals stay at 0.
- Message Batches API: 50% cheaper for invoices that don't need an instant answer (overnight runs).
- Prompt caching wouldn't help much here: the system prompt is short, and every document is different.

## 13. What is a false approval and why is it the main metric?

An invoice auto-approved while the extraction was wrong. Accuracy alone hides the danger. A system that is 95% accurate but approves its 5% of mistakes is worse than one that is 80% accurate and sends every doubt to a human.

## 14. Why is the test set synthetic, and what makes it hard?

Real invoices contain other companies' financial data. The generator ([generate_samples.py](scripts/generate_samples.py)) adds difficulty instead:
- 4 layouts, one held out from the baseline
- scans with rotation, blur and noise
- **phone photos:** a perspective warp, done with an 8×8 linear system solved by Gaussian elimination (no numpy), plus tilt, a light gradient and JPEG compression
- **multi-page** invoices with 32–45 lines
- Indian digit grouping, CGST/SGST vs IGST
- 7 planted problems

**Honest limit:** stamps, handwriting and real vendor quirks aren't covered.

## 15. What would break in production?

- **Race condition:** the duplicate check and the save aren't one transaction. Two copies arriving at the same moment on two workers could both pass. Fix: Postgres with a unique constraint on (vendor_key, invoice_number_norm).
- **No authentication:** the reviewer types their name, so the audit log is only as trustworthy as that. A real deployment needs a login.
- **SQLite:** fine for one process, not for many writers.

## Files

- [schema.py](src/invoice_pipeline/schema.py): the `Invoice` model, also the API output schema
- [extract_claude.py](src/invoice_pipeline/extract_claude.py): the Claude call, prompt, effort, fallback, refusal handling, cost per attempt
- [tiered.py](src/invoice_pipeline/tiered.py): Haiku → Opus escalation
- [validate.py](src/invoice_pipeline/validate.py): checks on the invoice itself
- [checks.py](src/invoice_pipeline/checks.py): duplicates and PO matching
- [store.py](src/invoice_pipeline/store.py): SQLite, review, audit log, CSV export
- [api.py](src/invoice_pipeline/api.py) and [static/review.html](src/invoice_pipeline/static/review.html): HTTP API and review screen
- [extract_baseline.py](src/invoice_pipeline/extract_baseline.py): the regex baseline
- [scripts/evaluate.py](scripts/evaluate.py) and [scripts/generate_samples.py](scripts/generate_samples.py): metrics and test set
