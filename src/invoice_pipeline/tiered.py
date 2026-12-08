"""Two-tier extraction: a cheap model first, a strong model only when needed.

Most invoices are easy. Claude Haiku 5.5 reads them correctly at about a
fortieth of Claude Opus 5.5's price, so it goes first. Its answer is checked by
the same validation rules the pipeline uses. Only if those rules fail, or the
call itself fails, does the invoice go to Opus.

The validation rules are the escalation trigger because they are free and they
catch the mistakes that matter: a misread digit breaks quantity x rate =
amount, or subtotal + tax = total. No model is asked "are you sure?".
"""

from __future__ import annotations

from .extract_claude import Attempt, ClaudeExtractor, ClaudeResult, ExtractionError
from .loader import Document
from .schema import Invoice
from .validate import TOL, validate


def same_numbers(a: Invoice, b: Invoice) -> bool:
    """Did two extractions read the same amounts?"""
    if len(a.line_items) != len(b.line_items):
        return False
    pairs = [(a.subtotal, b.subtotal), (a.tax_amount, b.tax_amount), (a.total, b.total)]
    pairs += [(x.amount, y.amount) for x, y in zip(a.line_items, b.line_items)]
    return all(abs(x - y) <= TOL for x, y in pairs)


class TieredExtractor:
    name = "tiered"

    def __init__(self, fast: ClaudeExtractor, strong: ClaudeExtractor):
        self.fast = fast
        self.strong = strong

    def extract(self, doc: Document) -> ClaudeResult:
        attempts: list[Attempt] = []
        first: ClaudeResult | None = None
        try:
            first = self.fast.extract(doc)
            attempts += first.attempts
            issues = validate(first.invoice)
            if not issues:
                return first  # the common, cheap path
            attempts[-1].outcome = "invalid"
            attempts[-1].detail = issues[0]
            reason = f"{self.fast.model}'s answer failed validation ({issues[0]})"
        except ExtractionError as e:
            attempts += e.attempts
            reason = str(e)
        except Exception as e:  # network or API error on the cheap tier: still try the strong one
            attempts.append(Attempt(self.fast.model, 0, 0, 0.0, "error", f"{type(e).__name__}: {e}"))
            reason = f"{self.fast.model} call failed ({type(e).__name__})"

        try:
            second = self.strong.extract(doc)
        except ExtractionError as e:
            raise ExtractionError(str(e), attempts + e.attempts) from e

        notes = [f"Escalated to {self.strong.model}: {reason}."]
        if first is not None and validate(second.invoice) and same_numbers(first.invoice, second.invoice):
            # Two independent reads agree and the maths still fails: the error is
            # most likely printed on the invoice, not a misread.
            notes.append("Both models read the same numbers, so the mistake is probably on the invoice itself.")
        return ClaudeResult(invoice=second.invoice, attempts=attempts + second.attempts, notes=notes)
