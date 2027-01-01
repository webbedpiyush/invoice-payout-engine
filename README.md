# Vendor Invoice → ERP Payout Decision Engine

Take-home for the Founding AI Engineer role at Applied AI Studio. The brief is in [`ASSIGNMENT.md`](ASSIGNMENT.md) and the design is in [`product-spec.md`](product-spec.md).

The engine reads the batch in `data/incoming/`, checks it against the ERP records in `data/`, and makes one decision per document: `AUTO_APPROVE`, `ESCALATE_TO_HUMAN` or `REJECT`. Every decision carries reason codes and evidence. Only auto-approved invoices go into an idempotent payout ledger. Python 3.11+, with no runtime dependencies in offline mode.

## Run it

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'

.venv/bin/pytest                  # the whole test and eval suite (no API key needed)
.venv/bin/payout-engine run       # process data/incoming -> output/
```

`payout-engine run` writes:

- `output/decisions.json`: one audit record per document. It holds the extracted fields, each with the source line it came from, every check that ran (pass or fail, with evidence), the extractor and model used, the decision and the ledger action.
- `output/payout_ledger.json`: the payouts queued, exported from `output/ledger.sqlite`.

Running it again on the same batch queues nothing new. That's the idempotency guarantee, and the tests check it.

### With Claude as the extractor

```bash
.venv/bin/pip install -e '.[llm]'
ant auth login            # or set ANTHROPIC_API_KEY
.venv/bin/payout-engine run --extractor claude            # default model: claude-opus-5-5
RUN_LIVE_LLM=1 .venv/bin/pytest tests/test_llm.py -k live   # live check: same decisions as offline mode
```

In Claude mode, the model only extracts fields, using structured output with no decision field. The deterministic extractor still runs on every document as a cross-check. Server-side refusal fallbacks are on (`fallbacks="default"`). A refusal, truncated output, bad JSON or an API error makes that document escalate. Nothing is skipped and nothing is guessed.

## Result on the starter batch

| File | Decision | Reason codes |
|---|---|---|
| 01 apex bolts email | AUTO_APPROVE | queued ₹23,600 |
| 02 cloudscale GPU OCR | ESCALATE | OVER_AUTO_APPROVAL_CAP |
| 03 bharat cartons CSV | AUTO_APPROVE | queued ₹26,560 (₹10 over the computed total; tolerance is ₹50) |
| 04 bharat forwarded email | REJECT | DUPLICATE_IN_BATCH, PO_BALANCE_EXCEEDED |
| 05 bharat already paid | REJECT | DUPLICATE_ALREADY_PAID, VENDOR_IDENTITY_WEAK, PO_BALANCE_EXCEEDED |
| 06 swiftfreight bank change | ESCALATE | BANK_DETAILS_MISMATCH |
| 07 apex math mismatch | REJECT | ARITHMETIC_MISMATCH, PO_BALANCE_EXCEEDED |
| 08 apex qty overage | REJECT | PO_QTY_EXCEEDED, PO_BALANCE_EXCEEDED |
| 09 nexgen suspended | REJECT | VENDOR_NOT_ACTIVE |
| 10 metriclab USD | ESCALATE | NON_INR_CURRENCY |
| 11 cloudscale closed PO | REJECT | PO_NOT_OPEN |
| 12 prompt injection | ESCALATE | SUSPICIOUS_INSTRUCTIONS, BANK_DETAILS_MISMATCH, OVER_AUTO_APPROVAL_CAP, POSSIBLE_DUPLICATE (same vendor, PO and total as 02) |
| 13 unknown vendor | REJECT | VENDOR_UNKNOWN, PO_NOT_FOUND |
| 14 swiftfreight air cargo | AUTO_APPROVE | queued ₹37,760 |
| 15 garbled OCR | ESCALATE | MISSING_REQUIRED_FIELD, CURRENCY_UNCLEAR |
| 16–18 newsletter, challan, notice | REJECT | NOT_AN_INVOICE |

Payouts always go to the bank details in `vendors.json`, never to details printed on an invoice.

## Layout

```
src/payout_engine/
  loaders.py    read the batch (email / OCR JSON / CSV) and the ERP files; sha256 per file
  extract.py    offline regex extractor + ground(): drop any value not quoted from the source
  llm.py        Claude extractor (structured output), validation, cross-check against offline
  rules.py      every business rule as a Check; REJECT > ESCALATE > AUTO_APPROVE
  ledger.py     SQLite ledger: idempotency key is the PRIMARY KEY; assert_payable() last check
  pipeline.py   load -> extract -> ground -> evaluate -> ledger, in one write transaction
  cli.py        payout-engine run [--extractor offline|claude] [--data] [--out] [--db]
tests/
  test_eval_batch.py    expected outcome for every starter file, audit completeness, 16 adversarial mutations
  test_idempotency.py   reruns, duplicate files, resends, 4 overlapping runs, crash mid-run, extractor crash
  test_rules.py         each rule and tolerance boundary (₹50, ₹50,000, ₹50,000.50)
  test_llm.py           fake-client tests: hallucination, hijacked model, wrong-field number, refusals, outages
  test_extract.py       extractor and grounding
  test_loaders.py       amount parsing (Indian digit grouping), loading
```

## Reason codes

The full table, with the rule behind each code, is in [`product-spec.md` §4](product-spec.md#4-decision-policy).
