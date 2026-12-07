"""load -> extract -> validate -> decide. One function per invoice."""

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
    status: str  # auto_approved | needs_review | failed
    invoice: dict | None = None
    issues: list[str] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    seconds: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


def process(path: str | Path, extractor) -> Result:
    doc = load(path)
    base = dict(file=Path(path).name, sha256=doc.sha256, extractor=extractor.name)
    try:
        out = extractor.extract(doc)
    except Exception as e:  # one bad file must not stop a batch
        return Result(**base, status="failed", issues=[f"{type(e).__name__}: {e}"])

    usage = {}
    if isinstance(out, Invoice):
        inv = out
    else:  # ClaudeResult carries usage and timing
        inv = out.invoice
        usage = dict(
            input_tokens=out.input_tokens, output_tokens=out.output_tokens,
            cost_usd=out.cost_usd, seconds=out.seconds,
        )
    issues = validate(inv)
    return Result(
        **base,
        status="needs_review" if issues else "auto_approved",
        invoice=inv.model_dump(),
        issues=issues,
        **usage,
    )
