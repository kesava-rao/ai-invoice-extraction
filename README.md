# AI Invoice Extraction Pipeline

Turns invoice PDFs and photos into structured, validated data for accounts payable. Claude reads the document, including scans, and returns JSON constrained to a schema. Business-rule checks then decide whether an invoice can be **auto-approved** or must go to a **human reviewer**.

**Stack:** Python, Claude API (structured outputs, native PDF and image input), Pydantic, PyMuPDF, FastAPI, SQLite, pytest

```
PDF / PNG / JPG ──► load ──► extract ──► validate ──► auto_approved
                    (hash,     (Claude or   (maths,       needs_review ──► human
                     text       rule-based   dates, GSTIN) failed       ──► human
                     layer)     baseline)
                                              └──► SQLite + invoices.csv + line_items.csv
```

## Design decisions

- **No separate OCR step.** The PDF or image goes straight to Claude, which reads both the text layer and the page image. Scanned PDFs and phone photos take the same path as digital PDFs.
- **Structured outputs.** `messages.parse(output_format=Invoice)` constrains the reply to the Pydantic schema in [schema.py](src/invoice_pipeline/schema.py), so there's no JSON-repair code.
- **Copy, don't correct.** The prompt tells the model to copy numbers exactly as printed, even when the vendor's arithmetic is wrong. If the model quietly "fixed" a wrong total, the error would never reach a reviewer. Checking the maths is the validator's job, not the model's.
- **Validation decides, not the model.** [validate.py](src/invoice_pipeline/validate.py) checks qty × rate = amount, that lines add up to the subtotal, that subtotal + tax = total (with 2-paisa tolerance for CGST/SGST rounding), valid dates in order, currency, and GSTIN format. Any issue sends the invoice to review, with a sentence explaining why.
- **Fail safe.** Extractor crashes, refusals, truncated output and unreadable files all become `failed` and go to a human. One bad file never stops a batch.
- **Deduplication.** Results are keyed by the file's SHA-256, so re-uploading an invoice returns the stored result instead of paying for a second extraction.
- **Refusal fallback.** Requests opt into the API's server-side fallback (`fallbacks: "default"`). If a safety classifier declines a request, it's retried on a fallback model inside the same call, and a remaining refusal is reported as `failed`.

## Evaluation

There are 40 synthetic invoices ([scripts/generate_samples.py](scripts/generate_samples.py)), each with a ground-truth JSON. Real invoices contain other companies' data, so the set is generated, but deliberately messy:

- 4 layouts with different labels, column orders and date formats (`07/02/2026`, `23 Oct 2026`, `2026-10-16`, `November 5, 2026`)
- the 4th layout is **held out**: the baseline's rules were never written for it
- 12 of 40 are **scans**: rasterised, rotated, blurred and noisy, with no text layer
- Indian digit grouping (`1,23,456.00`), CGST+SGST vs IGST, INR and USD
- 3 invoices contain a **vendor arithmetic error** that must be flagged, not approved

The safety metric is **false approvals**: invoices auto-approved even though the extraction was wrong. That's money paid on bad data with no human in the loop.

### Rule-based baseline (measured)

`python scripts/evaluate.py --extractor baseline`. These are regular expressions over the text layer, written while looking at the first three layouts.

| Subset | Files | Field accuracy | Fully correct | Failed (to human) | Auto-approved |
|---|---|---|---|---|---|
| Digital, known layout | 22 | 100.0% | 100.0% | 0 | 20 |
| Digital, **new** layout | 6 | 0.0% | 0.0% | 6 | 0 |
| Scans | 12 | 0.0% | 0.0% | 12 | 0 |
| **All** | 40 | 55.0% | 55.0% | 18 | 20 |

Vendor errors caught: 3/3. False approvals: 0.

Rules are perfect on layouts they were written for and useless on anything else: 18 of 40 invoices fall back to manual entry. Every new vendor means new rules. The validator still keeps it safe, with 0 false approvals.

### Claude (`claude-opus-5-5`)

**Not run yet:** it needs an `ANTHROPIC_API_KEY`. The command below fills in the same table plus cost per invoice and latency:

```bash
export ANTHROPIC_API_KEY=...
python scripts/evaluate.py --extractor claude
```

| Subset | Files | Field accuracy | Fully correct | Failed | Auto-approved |
|---|---|---|---|---|---|
| Digital, known layout | 22 | _pending_ | | | |
| Digital, new layout | 6 | _pending_ | | | |
| Scans | 12 | _pending_ | | | |

## Run it

```bash
python -m venv .venv && .venv/Scripts/pip install -r requirements.txt
.venv/Scripts/python scripts/generate_samples.py          # 40 labelled invoices in data/samples/
.venv/Scripts/python -m pytest -q                         # 23 tests, no API calls

cd src
python -m invoice_pipeline.cli ../data/samples --extractor baseline --out ../out
python -m invoice_pipeline.cli ../data/samples --extractor claude   --out ../out   # needs API key

uvicorn invoice_pipeline.api:app      # POST /invoices (file upload), GET /invoices?status=needs_review
```

## Tests

There are 23 tests, and none of them call the API: Claude is replaced by a fake client. They cover every validation rule, the rounding tolerance, the baseline on each known layout, fail-safe behaviour for scans, crashes, refusals and truncated output, the exact request sent to Claude for PDFs and images, cost calculation, and the upload API including duplicate detection.

## Limits and what I'd do next

- **Synthetic data.** The test set is generated. Real invoices bring stamps, handwriting, multi-page tables and photos taken at an angle. The next step is a small set of real, anonymised invoices.
- **One page per invoice in the samples.** The pipeline sends whole PDFs, but multi-page line-item tables are not yet in the test set.
- **No purchase-order matching.** Real accounts-payable systems check each invoice against the PO and goods receipt (three-way match). That's the natural next validation rule.
- **Cost control.** Every invoice goes to the largest model. Measuring a smaller model or lower effort on this eval is the obvious experiment once the Claude numbers exist.
