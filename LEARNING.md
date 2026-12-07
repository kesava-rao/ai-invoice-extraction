# Learning notes: AI Invoice Extraction

Read this before an interview. Each section is a question you may be asked.

## 1. Walk me through what happens to one invoice

[pipeline.py](src/invoice_pipeline/pipeline.py) `process()`:

1. **load** ([loader.py](src/invoice_pipeline/loader.py)): read the bytes, compute a SHA-256 hash (used for deduplication), and get the PDF text layer with PyMuPDF. If there's almost no text, it's a scan.
2. **extract**: either `ClaudeExtractor` (the PDF or image goes to the model) or `BaselineExtractor` (regex). Both return the same `Invoice` Pydantic model.
3. **validate** ([validate.py](src/invoice_pipeline/validate.py)): arithmetic and format checks, returning a list of human-readable issues.
4. **decide**: no issues means `auto_approved`, any issue means `needs_review`, and an exception means `failed`.

## 2. Why use an LLM instead of regex or a template tool?

I measured it. The regex baseline gets 100% on the 3 layouts I wrote rules for, and 0% on a 4th layout it never saw and on every scan. Each new vendor means new rules. An LLM reads layouts it has never seen, because it understands what "Amount due" or "Invoice Value" means, not where the text sits on the page.

## 3. How do you make sure the LLM returns valid JSON?

**Structured outputs.** `client.beta.messages.parse(..., output_format=Invoice)` sends the Pydantic schema to the API. Generation is constrained to match it, and the SDK hands back a validated `Invoice` object as `response.parsed_output`. There's no "please reply in JSON" in the prompt and no JSON-repair code.

## 4. Valid JSON can still be wrong. How do you catch wrong values?

The model can misread a digit, and the vendor can make a mistake. So I never trust a single number on its own. I check that the numbers agree with each other:

- quantity × rate = amount, for every line
- the line amounts add up to the subtotal
- subtotal + tax = total
- dates are real dates, and the due date isn't before the invoice date
- the GSTIN matches the 15-character format, and GST isn't charged without a GSTIN

A misread digit almost always breaks one of these equations, so it gets caught.

## 5. Why does the prompt say "copy numbers exactly, even if wrong"?

Three test invoices have a wrong printed total. If the model "helpfully" corrected the total, validation would pass and we would pay an amount the vendor never billed, with no record of the discrepancy. The model reads, the validator judges.

## 6. What is a false approval and why is it the main metric?

It's an invoice that was auto-approved while the extraction was wrong. Accuracy alone hides the danger. A system that is 95% accurate but approves its 5% of mistakes is worse than one that is 80% accurate and sends every doubt to a human. Both extractors are measured on this.

## 7. Scans: how does it work without OCR?

Claude accepts PDFs as `document` blocks and images as `image` blocks, and it reads the rendered pages visually. So a phone photo and a digital PDF take the same code path. The baseline has nothing to read on a scan, which is why it fails on all 12.

## 8. What if the API fails or refuses?

- Network or API errors: the SDK retries 429 and 5xx errors twice by default. If it still fails, the invoice becomes `failed` and the batch continues.
- `stop_reason == "refusal"`: raised as `ExtractionRefused`, and the invoice becomes `failed`. The request also opts into server-side fallback, so a declined request is first retried on a fallback model.
- `stop_reason == "max_tokens"`: treated as incomplete, never half-parsed.

## 9. How would you control cost at scale?

- Deduplication by file hash, so the same invoice is never paid for twice.
- Run the eval with a smaller model or lower effort and compare the false-approval count. Switch only if it holds.
- The Message Batches API costs half as much for invoices that don't need an instant answer.

## 10. Why is the test set synthetic?

Real invoices contain other companies' financial data. The generator adds realistic difficulty instead: four layouts, one held out, scans with rotation and noise, Indian digit grouping, CGST/SGST vs IGST, and planted vendor errors. The honest limit is that real-world mess (stamps, handwriting, multi-page tables) is not covered yet.

## Files

- [schema.py](src/invoice_pipeline/schema.py): the `Invoice` model, which is also the API output schema
- [extract_claude.py](src/invoice_pipeline/extract_claude.py): the Claude call, prompt, refusal handling and cost
- [extract_baseline.py](src/invoice_pipeline/extract_baseline.py): the regex baseline
- [validate.py](src/invoice_pipeline/validate.py): business rules
- [scripts/evaluate.py](scripts/evaluate.py): metrics
- [scripts/generate_samples.py](scripts/generate_samples.py): the test set
