"""load -> extract -> ground -> evaluate -> ledger, and the JSON outputs."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .extract import Extractor, OfflineExtractor, ground
from .ledger import Ledger
from .loaders import load_batch, load_erp
from .models import Decision, DecisionRecord, Document, Extraction, to_jsonable
from .rules import BatchState, evaluate


@dataclass
class RunResult:
    run_id: str
    records: list[DecisionRecord]
    ledger_rows: list[dict[str, Any]]
    decisions_path: Path
    ledger_path: Path


def safe_extract(extractor: Extractor, doc: Document) -> Extraction:
    """An extractor crash becomes an EXTRACTION_FAILED escalation, never a skipped file."""
    if doc.load_error:
        return Extraction(extractor=extractor.name, error=doc.load_error)
    try:
        ex = extractor.extract(doc)
    except Exception as e:  # noqa: BLE001 - any failure must fail closed
        return Extraction(extractor=getattr(extractor, "name", "?"), error=f"{type(e).__name__}: {e}")
    return ground(doc, ex)


def run(
    data_dir: Path,
    out_dir: Path,
    extractor: Extractor | None = None,
    db_path: Path | None = None,
    incoming_dir: Path | None = None,
) -> RunResult:
    extractor = extractor or OfflineExtractor()
    out_dir.mkdir(parents=True, exist_ok=True)
    db_path = db_path or out_dir / "ledger.sqlite"
    run_id = uuid.uuid4().hex[:12]
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    erp = load_erp(data_dir)
    docs = load_batch(incoming_dir or data_dir / "incoming")
    # Extraction (possibly slow LLM calls) happens before taking the ledger lock.
    extractions = [safe_extract(extractor, d) for d in docs]

    ledger = Ledger(db_path)
    records: list[DecisionRecord] = []
    try:
        ledger.begin()
        state = BatchState(ledger=ledger)
        for doc, ex in zip(docs, extractions):
            rec = evaluate(doc, ex, erp, state)
            if rec.decision == Decision.AUTO_APPROVE:
                inserted = ledger.queue(rec, erp.vendors[rec.vendor_id], run_id, now)
                rec.ledger_action = "inserted" if inserted else "already_in_ledger"
            records.append(rec)
        ledger.commit()
        rows = ledger.export()
    except BaseException:
        ledger.rollback()
        raise
    finally:
        ledger.close()

    counts = {d.value: sum(r.decision == d for r in records) for d in Decision}
    decisions_doc = {
        "run": {
            "run_id": run_id,
            "generated_at": now,
            "extractor": extractor.name,
            "model": getattr(extractor, "model", None),
            "documents": len(records),
            "counts": counts,
            "new_payouts": sum(r.ledger_action == "inserted" for r in records),
        },
        "decisions": [r.to_dict() for r in records],
    }
    decisions_path = out_dir / "decisions.json"
    ledger_path = out_dir / "payout_ledger.json"
    _atomic_write_json(decisions_path, decisions_doc)
    _atomic_write_json(ledger_path, rows)
    return RunResult(run_id, records, rows, decisions_path, ledger_path)


def _atomic_write_json(path: Path, obj: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(to_jsonable(obj), indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, path)
