"""Extract invoice fields with Claude.

The PDF or image goes straight to the model: Claude reads both the text layer
and the page images, so scanned invoices need no separate OCR step. Structured
outputs (`output_format=Invoice`) constrain the reply to our schema.

Two models are used (see tiered.py): Claude Haiku 5.5 reads every invoice
first, because it is 40x cheaper, and Claude Opus 5.5 gets a second look only
when Haiku's answer fails validation.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field

import anthropic

from .loader import Document
from .schema import Invoice

FAST_MODEL = os.environ.get("INVOICE_FAST_MODEL", "claude-haiku-5-5")
STRONG_MODEL = os.environ.get("INVOICE_STRONG_MODEL", "claude-opus-5-5")

# USD per million tokens (input, output), for cost reporting.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-opus-5-5": (4.0, 20.0),
}

# Server-side fallback retries a request that a safety classifier declined on
# another model, inside the same call. Haiku 5.5 does not support it (the API
# returns 400 if you ask), so it is only switched on for the models below.
SUPPORTS_FALLBACK = {"claude-opus-5-5"}

SYSTEM = """You extract data from invoices for an accounts-payable system.

Copy numbers exactly as printed, even if the invoice's own arithmetic is wrong:
a separate validation step checks the maths, and silently "fixing" a number
would hide an error from the reviewer. Strip currency symbols and thousands
separators (Indian grouping like 1,23,456.00 means 123456.00).

Normalise dates to YYYY-MM-DD. For numeric dates like 05/11/2026, assume
day/month/year unless the invoice clearly uses another order.
tax_amount is all tax added together (CGST + SGST, or IGST).
If the invoice runs over several pages, include the line items from every page,
in order, and take the totals from the page that prints them.
Use null for optional fields that are not printed. Never invent values."""


@dataclass
class Attempt:
    """One model call. A tiered extraction can have two."""
    model: str
    input_tokens: int
    output_tokens: int
    seconds: float
    outcome: str  # ok | invalid | error
    detail: str = ""

    @property
    def cost_usd(self) -> float:
        pin, pout = PRICES.get(self.model, (0.0, 0.0))
        return (self.input_tokens * pin + self.output_tokens * pout) / 1_000_000


@dataclass
class ClaudeResult:
    invoice: Invoice
    attempts: list[Attempt] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # extra context for the reviewer

    @property
    def model(self) -> str:
        return self.attempts[-1].model

    @property
    def input_tokens(self) -> int:
        return sum(a.input_tokens for a in self.attempts)

    @property
    def output_tokens(self) -> int:
        return sum(a.output_tokens for a in self.attempts)

    @property
    def seconds(self) -> float:
        return sum(a.seconds for a in self.attempts)

    @property
    def cost_usd(self) -> float:
        return sum(a.cost_usd for a in self.attempts)


class ExtractionError(RuntimeError):
    """Raised with the attempt attached, so the cost of a failed call is still counted."""

    def __init__(self, message: str, attempts: list[Attempt]):
        super().__init__(message)
        self.attempts = attempts


class ExtractionRefused(ExtractionError):
    """stop_reason == "refusal": the model declined. Never parse a refusal."""


class ClaudeExtractor:
    def __init__(self, client: anthropic.Anthropic | None = None, model: str = STRONG_MODEL,
                 effort: str = "high"):
        self.client = client or anthropic.Anthropic()
        self.model = model
        self.effort = effort
        self.name = model

    def _content_block(self, doc: Document) -> dict:
        source = {"type": "base64", "media_type": doc.media_type, "data": doc.b64}
        kind = "document" if doc.media_type == "application/pdf" else "image"
        return {"type": kind, "source": source}

    def _request(self, doc: Document) -> dict:
        req = dict(
            model=self.model,
            max_tokens=16000,
            thinking={"type": "adaptive"},
            # effort trades thinking depth for cost and speed. Set explicitly so a
            # change in the API default can't silently change our numbers.
            output_config={"effort": self.effort},
            system=SYSTEM,
            messages=[{
                "role": "user",
                "content": [self._content_block(doc), {"type": "text", "text": "Extract this invoice."}],
            }],
            output_format=Invoice,
        )
        if self.model in SUPPORTS_FALLBACK:
            req |= dict(betas=["server-side-fallback-2026-07-01"], fallbacks="default")
        return req

    def extract(self, doc: Document) -> ClaudeResult:
        t0 = time.perf_counter()
        response = self.client.beta.messages.parse(**self._request(doc))
        attempt = Attempt(
            model=self.model,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            seconds=time.perf_counter() - t0,
            outcome="ok",
        )
        if response.stop_reason == "refusal":
            attempt.outcome = "error"
            raise ExtractionRefused(f"{doc.path.name}: {self.model} declined ({response.stop_details})", [attempt])
        if response.stop_reason == "max_tokens" or response.parsed_output is None:
            attempt.outcome = "error"
            raise ExtractionError(
                f"{doc.path.name}: incomplete response from {self.model} (stop_reason={response.stop_reason})",
                [attempt])
        return ClaudeResult(invoice=response.parsed_output, attempts=[attempt])
