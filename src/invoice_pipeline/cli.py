"""Process a folder of invoices.

python -m invoice_pipeline.cli data/samples --extractor claude --out out/
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .loader import IMAGE_TYPES
from .pipeline import process
from .store import Store, export_csv


def get_extractor(name: str):
    if name == "claude":
        from .extract_claude import ClaudeExtractor
        return ClaudeExtractor()
    from .extract_baseline import BaselineExtractor
    return BaselineExtractor()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("folder", type=Path)
    ap.add_argument("--extractor", choices=["claude", "baseline"], default="claude")
    ap.add_argument("--out", type=Path, default=Path("out"))
    args = ap.parse_args(argv)

    files = sorted(p for p in args.folder.iterdir() if p.suffix.lower() in {".pdf", *IMAGE_TYPES})
    extractor = get_extractor(args.extractor)
    args.out.mkdir(parents=True, exist_ok=True)
    store = Store(args.out / "invoices.db")

    results = []
    for p in files:
        r = process(p, extractor)
        store.save(r)
        results.append(r)
        print(f"{r.status:14} {p.name}" + (f"  <- {r.issues[0]}" if r.issues else ""))

    (args.out / "results.jsonl").write_text("\n".join(json.dumps(r.to_dict()) for r in results), encoding="utf-8")
    export_csv(results, args.out)
    counts = {s: sum(r.status == s for r in results) for s in ("auto_approved", "needs_review", "failed")}
    cost = sum(r.cost_usd for r in results)
    print(f"\n{len(results)} files: {counts}  cost ${cost:.4f}  -> {args.out}/")


if __name__ == "__main__":
    main()
