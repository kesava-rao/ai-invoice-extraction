import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from invoice_pipeline.schema import Invoice, LineItem  # noqa: E402

SAMPLES = ROOT / "data" / "samples"


def make_invoice(**over) -> Invoice:
    base = dict(
        vendor_name="Kaveri Office Supplies Pvt Ltd", vendor_gstin="29AAKCK4471M1Z2", invoice_number="INV-1",
        invoice_date="2026-11-01", due_date="2026-11-30", currency="INR", bill_to="Riverstone Analytics",
        po_number="PO-1",
        line_items=[LineItem(description="Toner", quantity=2, unit_price=1500, amount=3000),
                    LineItem(description="Paper", quantity=10, unit_price=280, amount=2800)],
        subtotal=5800, tax_amount=1044, total=6844,
    )
    return Invoice(**(base | over))


def sample(pattern: str) -> Path:
    files = sorted(SAMPLES.glob(pattern))
    if not files:
        pytest.skip("run scripts/generate_samples.py first")
    return files[0]


class FakeMessages:
    """Stands in for client.beta.messages. `script` maps a model name to the
    responses it returns, in order. No network, no cost."""

    def __init__(self, script: dict):
        self.script = {m: list(rs) for m, rs in script.items()}
        self.calls = []

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        r = self.script[kwargs["model"]].pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def response(model, parsed=None, stop_reason="end_turn", tokens=(2000, 500)):
    return SimpleNamespace(stop_reason=stop_reason, stop_details=None, parsed_output=parsed,
                           usage=SimpleNamespace(input_tokens=tokens[0], output_tokens=tokens[1]), model=model)


def fake_client(script: dict):
    msgs = FakeMessages(script)
    return SimpleNamespace(beta=SimpleNamespace(messages=msgs)), msgs
