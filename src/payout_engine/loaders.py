"""Read the incoming batch and the trusted ERP records.

Loading never guesses: a file that can't be read becomes a Document with
load_error set, and the pipeline escalates it instead of skipping it.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .models import Document


@dataclass
class ERP:
    vendors: dict[str, dict[str, Any]]  # vendor_id -> record
    purchase_orders: dict[str, dict[str, Any]]  # po_number -> record
    past_payouts: list[dict[str, Any]]


def load_erp(data_dir: Path) -> ERP:
    vendors = json.loads((data_dir / "vendors.json").read_text())
    pos = json.loads((data_dir / "purchase_orders.json").read_text())
    past = json.loads((data_dir / "past_payouts.json").read_text())
    return ERP(
        vendors={v["vendor_id"]: v for v in vendors},
        purchase_orders={p["po_number"]: p for p in pos},
        past_payouts=list(past),
    )


def _sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def load_batch(incoming_dir: Path) -> list[Document]:
    """Every file in incoming_dir, in sorted filename order (stable across runs)."""
    docs: list[Document] = []
    for path in sorted(p for p in incoming_dir.iterdir() if p.is_file() and not p.name.startswith(".")):
        docs.extend(load_file(path))
    return docs


def load_file(path: Path) -> list[Document]:
    raw = path.read_bytes()
    digest = _sha256(raw)
    name = path.name
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        return [Document(name, name, digest, "unknown", "", load_error=f"not utf-8: {e}")]

    suffix = path.suffix.lower()
    if suffix == ".csv":
        return _load_csv(name, digest, text)
    if suffix == ".json":
        try:
            obj = json.loads(text)
        except json.JSONDecodeError as e:
            return [Document(name, name, digest, "unknown", text, load_error=f"invalid json: {e}")]
        if not isinstance(obj, dict) or not isinstance(obj.get("raw_text"), str):
            return [Document(name, name, digest, "unknown", text, load_error="json has no raw_text string")]
        return [Document(name, name, digest, "ocr", obj["raw_text"])]
    return [Document(name, name, digest, "email", text)]


def _load_csv(name: str, digest: str, text: str) -> list[Document]:
    """One Document per invoice number; rows sharing an invoice number are its lines."""
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or "invoice_no" not in reader.fieldnames:
        return [Document(name, name, digest, "unknown", text, load_error="csv has no invoice_no column")]
    header = ",".join(reader.fieldnames)
    groups: dict[str, list[tuple[dict[str, str], str]]] = {}
    lines = text.splitlines()
    for i, row in enumerate(reader, start=1):
        key = (row.get("invoice_no") or "").strip() or f"row{i}"
        groups.setdefault(key, []).append((row, lines[i] if i < len(lines) else ""))
    docs = []
    for inv, rows in groups.items():
        doc_id = name if len(groups) == 1 else f"{name}#{inv}"
        # The text used for grounding is the header plus this invoice's raw rows.
        row_text = "\n".join([header] + [r[1] for r in rows])
        docs.append(Document(doc_id, name, digest, "csv", row_text, structured={"rows": [r[0] for r in rows]}))
    return docs
