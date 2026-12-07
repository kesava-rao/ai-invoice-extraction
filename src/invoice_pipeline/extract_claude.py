"""Extract invoice fields with Claude.

The PDF or image goes straight to the model: Claude reads both the text layer
and the page images, so scanned invoices need no separate OCR step. Structured
outputs (`output_format=Invoice`) constrain the reply to our schema.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass

import anthropic

from .loader import Document
from .schema import Invoice

MODEL = os.environ.get("INVOICE_MODEL", "claude-opus-5-5")
# USD per million tokens (input, output) for cost reporting.
PRICES = {"claude-opus-5-5": (4.0, 20.0)}

SYSTEM = """You extract data from invoices for an accounts-payable system.

Copy numbers exactly as printed, even if the invoice's own arithmetic is wrong:
a separate validation step checks the maths, and silently "fixing" a number
would hide an error from the reviewer. Strip currency symbols and thousands
separators (Indian grouping like 1,23,456.00 means 123456.00).

Normalise dates to YYYY-MM-DD. For numeric dates like 05/11/2026, assume
day/month/year unless the invoice clearly uses another order.
tax_amount is all tax added together (CGST + SGST, or IGST).
Use null for optional fields that are not printed. Never invent values."""


class ExtractionRefused(RuntimeError):
    pass


@dataclass
class ClaudeResult:
    invoice: Invoice
    input_tokens: int
    output_tokens: int
    seconds: float
    model: str

    @property
    def cost_usd(self) -> float:
        pin, pout = PRICES.get(self.model, (0.0, 0.0))
        return (self.input_tokens * pin + self.output_tokens * pout) / 1_000_000


class ClaudeExtractor:
    name = "claude"

    def __init__(self, client: anthropic.Anthropic | None = None, model: str = MODEL):
        self.client = client or anthropic.Anthropic()
        self.model = model

    def _content_block(self, doc: Document) -> dict:
        source = {"type": "base64", "media_type": doc.media_type, "data": doc.b64}
        kind = "document" if doc.media_type == "application/pdf" else "image"
        return {"type": kind, "source": source}

    def extract(self, doc: Document) -> ClaudeResult:
        t0 = time.perf_counter()
        response = self.client.beta.messages.parse(
            model=self.model,
            max_tokens=16000,
            thinking={"type": "adaptive"},
            system=SYSTEM,
            messages=[
                {
                    "role": "user",
                    "content": [
                        self._content_block(doc),
                        {"type": "text", "text": "Extract this invoice."},
                    ],
                }
            ],
            output_format=Invoice,
            # If a safety classifier declines the request, the API retries it on
            # a fallback model inside the same call instead of failing.
            betas=["server-side-fallback-2026-07-01"],
            extra_body={"fallbacks": "default"},
        )
        seconds = time.perf_counter() - t0
        if response.stop_reason == "refusal":
            raise ExtractionRefused(f"{doc.path.name}: model declined ({response.stop_details})")
        if response.stop_reason == "max_tokens" or response.parsed_output is None:
            raise RuntimeError(f"{doc.path.name}: incomplete response (stop_reason={response.stop_reason})")
        return ClaudeResult(
            invoice=response.parsed_output,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            seconds=seconds,
            model=response.model,
        )
