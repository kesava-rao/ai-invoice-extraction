"""Score an extractor against the labelled samples.

python scripts/evaluate.py --extractor baseline
python scripts/evaluate.py --extractor claude      # needs ANTHROPIC_API_KEY, costs money

Metrics:
- field accuracy: share of the 10 header fields that are exactly right
  (numbers within 0.02, names case-insensitive)
- line items: invoice counts as correct only if every line matches
- fully correct: every field and every line right
- vendor errors caught: invoices whose printed total is wrong must be flagged
- false approvals: auto-approved but the extraction is actually wrong. This is
  the number that matters most: it is money paid on bad data with no human check.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from invoice_pipeline.cli import get_extractor  # noqa: E402
from invoice_pipeline.pipeline import process  # noqa: E402

SAMPLES = ROOT / "data" / "samples"
TEXT_FIELDS = ["vendor_name", "vendor_gstin", "invoice_number", "invoice_date", "due_date", "currency", "bill_to"]
NUM_FIELDS = ["subtotal", "tax_amount", "total"]


def norm(s):
    return " ".join(str(s).lower().split()) if s is not None else None


def field_ok(name, got, want) -> bool:
    if name in NUM_FIELDS:
        return got is not None and abs(float(got) - float(want)) <= 0.02
    return norm(got) == norm(want)


def lines_ok(got: list, want: list) -> bool:
    if len(got) != len(want):
        return False
    return all(
        norm(g["description"]) == norm(w["description"])
        and abs(g["quantity"] - w["quantity"]) < 1e-9
        and abs(g["unit_price"] - w["unit_price"]) <= 0.02
        and abs(g["amount"] - w["amount"]) <= 0.02
        for g, w in zip(got, want)
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--extractor", choices=["claude", "baseline"], default="baseline")
    args = ap.parse_args()
    extractor = get_extractor(args.extractor)

    rows = []
    for truth_path in sorted((SAMPLES / "truth").glob("*.json")):
        truth = json.loads(truth_path.read_text())
        file = next(SAMPLES.glob(truth_path.stem + ".*"))
        r = process(file, extractor)
        inv = r.invoice or {}
        fields = {f: bool(inv) and field_ok(f, inv.get(f), truth[f]) for f in TEXT_FIELDS + NUM_FIELDS}
        li = bool(inv) and lines_ok(inv.get("line_items", []), truth["line_items"])
        correct = all(fields.values()) and li
        rows.append({
            "file": file.name,
            "kind": "scan" if "scan" in truth["_kind"]
            else ("digital, new layout" if truth["_layout"] == "statement" else "digital, known layout"),
            "layout": truth["_layout"], "status": r.status, "expected": truth["_expected_status"],
            "fields": fields, "lines_ok": li, "correct": correct, "issues": r.issues,
            "cost_usd": r.cost_usd, "seconds": r.seconds,
        })
        mark = "OK " if correct else "BAD"
        print(f"{mark} {r.status:14} {file.name}" + (f"  <- {r.issues[0]}" if r.issues else ""))

    def summarise(subset):
        n = len(subset)
        if not n:
            return None
        n_fields = len(TEXT_FIELDS + NUM_FIELDS)
        return {
            "n": n,
            "field_acc": sum(sum(r["fields"].values()) for r in subset) / (n * n_fields),
            "lines_acc": sum(r["lines_ok"] for r in subset) / n,
            "fully_correct": sum(r["correct"] for r in subset) / n,
            "failed": sum(r["status"] == "failed" for r in subset),
            "auto_approved": sum(r["status"] == "auto_approved" for r in subset),
        }

    groups = defaultdict(list)
    for r in rows:
        groups["all"].append(r)
        groups[r["kind"]].append(r)
    errs = [r for r in rows if r["expected"] == "needs_review"]
    caught = sum(r["status"] != "auto_approved" for r in errs)
    false_approvals = sum(r["status"] == "auto_approved" and not r["correct"] for r in rows)
    cost = sum(r["cost_usd"] for r in rows)
    secs = [r["seconds"] for r in rows if r["seconds"]]

    print(f"\n## {args.extractor}\n")
    print("| Subset | Files | Field accuracy | Line items correct | Fully correct | Failed | Auto-approved |")
    print("|---|---|---|---|---|---|---|")
    for name in ("all", "digital, known layout", "digital, new layout", "scan"):
        s = summarise(groups[name])
        if s:
            print(f"| {name} | {s['n']} | {s['field_acc']:.1%} | {s['lines_acc']:.1%} | {s['fully_correct']:.1%} "
                  f"| {s['failed']} | {s['auto_approved']} |")
    print(f"\nVendor arithmetic errors caught: {caught}/{len(errs)}")
    print(f"False approvals (auto-approved but wrong): {false_approvals}")
    if secs:
        print(f"Cost: ${cost:.4f} total, ${cost / len(rows):.4f} per invoice; "
              f"latency avg {sum(secs) / len(secs):.1f}s")

    out = ROOT / "eval"
    out.mkdir(exist_ok=True)
    (out / f"results_{args.extractor}.json").write_text(json.dumps(rows, indent=2))


if __name__ == "__main__":
    main()
