"""load -> extract -> validate -> check against history -> decide. One function per invoice."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path

from .loader import load
from .schema import Invoice
from .validate import validate


@dataclass
class Result:
    file: str
    sha256: str
    extractor: str
    status: str  # auto_approved | needs_review | failed  (a reviewer later sets approved | rejected)
    invoice: dict | None = None
    issues: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # context for the reviewer, not problems
    attempts: list[dict] = field(default_factory=list)  # one per model call
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    seconds: float = 0.0

    @property
    def escalated(self) -> bool:
        return len(self.attempts) > 1

    def to_dict(self) -> dict:
        return asdict(self) | {"escalated": self.escalated}


def _usage(attempts) -> dict:
    return dict(
        attempts=[asdict(a) | {"cost_usd": a.cost_usd} for a in attempts],
        input_tokens=sum(a.input_tokens for a in attempts),
        output_tokens=sum(a.output_tokens for a in attempts),
        cost_usd=sum(a.cost_usd for a in attempts),
        seconds=sum(a.seconds for a in attempts),
    )


def process(path: str | Path, extractor, checks=None) -> Result:
    """`checks` (checks.Checks) adds duplicate and purchase-order checks against
    invoices already stored. Without it, each invoice is judged on its own."""
    doc = load(path)
    base = dict(file=Path(path).name, sha256=doc.sha256, extractor=extractor.name)
    try:
        out = extractor.extract(doc)
    except Exception as e:  # one bad file must not stop a batch
        # A failed model call still costs money: keep its usage.
        return Result(**base, status="failed", issues=[f"{type(e).__name__}: {e}"],
                      **_usage(getattr(e, "attempts", [])))

    if isinstance(out, Invoice):  # baseline
        inv, usage, notes = out, {}, []
    else:  # ClaudeResult carries usage, timing and reviewer notes
        inv, usage, notes = out.invoice, _usage(out.attempts), out.notes

    issues = validate(inv)
    if checks is not None:
        issues += checks.run(inv, doc.sha256)
    return Result(
        **base,
        status="needs_review" if issues else "auto_approved",
        invoice=inv.model_dump(),
        issues=issues,
        notes=notes,
        **usage,
    )
