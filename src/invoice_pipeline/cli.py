"""Process a folder of invoices.

python -m invoice_pipeline.cli data/samples --extractor tiered --po data/samples/purchase_orders.csv --out out/
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .checks import Checks, PoBook
from .loader import IMAGE_TYPES
from .pipeline import process
from .store import Store, export_csv

EXTRACTORS = ["tiered", "haiku", "opus", "baseline"]


def get_extractor(name: str):
    """tiered: Haiku first, Opus when validation fails (default).
    haiku / opus: one model only, for comparison. baseline: regex, no API."""
    if name == "baseline":
        from .extract_baseline import BaselineExtractor
        return BaselineExtractor()
    import anthropic

    from .extract_claude import FAST_MODEL, STRONG_MODEL, ClaudeExtractor
    client = anthropic.Anthropic()
    fast = ClaudeExtractor(client, FAST_MODEL, effort="low")
    strong = ClaudeExtractor(client, STRONG_MODEL, effort="high")
    if name == "haiku":
        return fast
    if name == "opus":
        return strong
    from .tiered import TieredExtractor
    return TieredExtractor(fast, strong)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("folder", type=Path)
    ap.add_argument("--extractor", choices=EXTRACTORS, default="tiered")
    ap.add_argument("--po", type=Path, help="purchase order CSV; enables PO matching")
    ap.add_argument("--out", type=Path, default=Path("out"))
    args = ap.parse_args(argv)

    files = sorted(p for p in args.folder.iterdir() if p.suffix.lower() in {".pdf", *IMAGE_TYPES})
    extractor = get_extractor(args.extractor)
    args.out.mkdir(parents=True, exist_ok=True)
    store = Store(args.out / "invoices.db")
    checks = Checks(store, PoBook.from_csv(args.po) if args.po else None)

    results = []
    for p in files:
        r = process(p, extractor, checks)
        store.save(r, stored_path=str(p.resolve()))
        results.append(r)
        print(f"{r.status:14} {p.name}" + (f"  <- {r.issues[0]}" if r.issues else ""))

    (args.out / "results.jsonl").write_text("\n".join(json.dumps(r.to_dict()) for r in results), encoding="utf-8")
    export_csv(results, args.out)
    counts = {s: sum(r.status == s for r in results) for s in ("auto_approved", "needs_review", "failed")}
    cost = sum(r.cost_usd for r in results)
    escalated = sum(r.escalated for r in results)
    print(f"\n{len(results)} files: {counts}  escalated {escalated}  cost ${cost:.4f}  -> {args.out}/")


if __name__ == "__main__":
    main()
