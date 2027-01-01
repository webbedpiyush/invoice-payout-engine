"""payout-engine run [--extractor offline|claude] [--data DIR] [--out DIR] [--db FILE]"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .extract import OfflineExtractor
from .pipeline import run


def build_extractor(name: str, model: str | None):
    if name == "offline":
        return OfflineExtractor()
    if name == "claude":
        from .llm import ClaudeExtractor  # imported lazily: offline mode needs no SDK

        return ClaudeExtractor(model=model) if model else ClaudeExtractor()
    raise SystemExit(f"unknown extractor {name!r}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="payout-engine", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="process data/incoming and write decisions + ledger")
    r.add_argument("--data", type=Path, default=Path("data"), help="folder with vendors/POs/past payouts + incoming/")
    r.add_argument("--incoming", type=Path, default=None, help="override the incoming folder")
    r.add_argument("--out", type=Path, default=Path("output"))
    r.add_argument("--db", type=Path, default=None, help="ledger database (default: OUT/ledger.sqlite)")
    r.add_argument("--extractor", choices=["offline", "claude"], default="offline")
    r.add_argument("--model", default=None, help="Claude model for --extractor claude")
    args = p.parse_args(argv)

    result = run(args.data, args.out, build_extractor(args.extractor, args.model), args.db, args.incoming)
    width = max(len(r.document_id) for r in result.records)
    for rec in result.records:
        extra = f"  ledger={rec.ledger_action}" if rec.ledger_action != "none" else ""
        print(f"{rec.document_id:<{width}}  {rec.decision.value:<18} {','.join(rec.reason_codes) or '-'}{extra}")
    new = sum(r.ledger_action == "inserted" for r in result.records)
    print(f"\nrun {result.run_id}: {len(result.records)} documents, {new} new payouts, "
          f"{len(result.ledger_rows)} in ledger -> {result.decisions_path}, {result.ledger_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
