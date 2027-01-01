# Product spec: invoice → payout decision engine

## 1. The problem in one paragraph

Accounts payable receives invoices as emails, OCR dumps and CSV exports. Every one needs a decision: pay automatically, send to a person, or reject. A wrong "pay" is expensive and often can't be undone (BEC fraud, double payment, overbilling). A wrong "send to a person" only costs a few minutes of someone's time. So the engine is built to fail closed. It auto-approves only when every check passes on data it can trace back to the source text and to the ERP records. Anything uncertain goes to a person.

## 2. Pipeline

```
data/incoming/*  ──►  load  ──►  extract  ──►  ground  ──►  resolve  ──►  rules  ──►  decide  ──►  ledger
   (files)         (bytes,     (LLM or        (every      (vendor,     (pure       (REJECT >     (SQLite,
                   sha256,      offline        value must  PO from      functions,  ESCALATE >    unique
                   doc kind)    rules)         appear in   ERP only)    evidence)   APPROVE)      idempotency
                                               source)                                           key)
```

1. **Load.** Read each file, record its sha256 and type (email text, OCR JSON, CSV). CSV rows are already structured, so they're parsed deterministically and never go through the LLM.
2. **Extract.** Turn unstructured text into a fixed schema: document type, invoice number, vendor name, GSTIN, PO, currency, line items, subtotal, GST, grand total, bank account and IFSC, with a source quote for each field. There are two extractors behind one interface:
   - `offline`: deterministic regex extractor. It's the default, needs no key, and the test suite runs on it.
   - `claude`: Claude structured output (JSON schema). In this mode the offline extractor also runs, and if the two disagree on a money or identity field, the invoice goes to a person.
3. **Ground.** Every extracted value must literally appear in the source text (after normalising commas and spaces). Any value that doesn't is dropped and recorded as `ungrounded`. This stops a hallucinated, or injected, PO number or bank account from reaching the rules.
4. **Resolve.** The vendor is looked up by GSTIN, then by exact normalised name. The PO is looked up by number. Payout bank details always come from `vendors.json`, never from the invoice.
5. **Rules.** Each business rule is a pure function that returns a `Check` (name, passed, reason code, severity, evidence).
6. **Decide.** Any failed `reject` check gives `REJECT`. Otherwise any failed `escalate` check gives `ESCALATE_TO_HUMAN`. Otherwise `AUTO_APPROVE`. Every reason code is kept, not just the first one.
7. **Ledger.** Only `AUTO_APPROVE` decisions are written, to SQLite with a `UNIQUE` idempotency key, inside a transaction. `payout_ledger.json` is exported from that table.

## 3. Where the line sits between LLM and deterministic code

| The LLM owns | Deterministic code owns |
|---|---|
| Reading messy text and filling a fixed extraction schema | Parsing CSV and JSON containers |
| Suggesting the document type (invoice or not) | Checking every extracted value against the source (grounding) |
| | Parsing amounts as `Decimal`, never floats |
| | Vendor and PO lookup, bank-detail comparison |
| | Every business rule, tolerance and cap |
| | Duplicate detection and the idempotency key |
| | The decision itself and the ledger write |
| | Detecting instruction-like text ("ignore the cap", "SYSTEM OVERRIDE") |

Why: extraction is the only part where the input is open-ended and a model beats regex. Everything after it is policy, which has to be exact, explainable to an auditor and the same on every run. The model's output schema has **no decision field**, so a prompt injection can at worst corrupt extracted fields. Those still have to be grounded in the source text and match the ERP record (vendor, PO, bank, amounts) before anything is paid.

## 4. Decision policy

Reject means the document is invalid or breaks policy and should go back to the vendor. Escalate means it may be valid but needs a person (fraud risk, money cap, missing data).

| Reason code | Severity | Rule |
|---|---|---|
| `NOT_AN_INVOICE` | reject | newsletter, notice, delivery challan ("NOT A TAX INVOICE") |
| `VENDOR_UNKNOWN` | reject | not in `vendors.json` |
| `VENDOR_NOT_ACTIVE` | reject | status is not `active` |
| `PO_NOT_FOUND` / `PO_VENDOR_MISMATCH` / `PO_NOT_OPEN` | reject | PO must exist, belong to the vendor and be `open` or `partially_billed` |
| `PO_LINE_NOT_FOUND` / `PO_QTY_EXCEEDED` / `PO_PRICE_EXCEEDED` | reject | each line must be on the PO, with qty and unit price at or below the PO (no tolerance on lines) |
| `ARITHMETIC_MISMATCH` | reject | qty × price = line amount; lines = subtotal; subtotal + GST = grand total within ₹50; GST = subtotal × PO GST rate within ₹50 |
| `DUPLICATE_ALREADY_PAID` | reject | same vendor and normalised invoice number in `past_payouts.json`, or already in our ledger from a different source file |
| `DUPLICATE_IN_BATCH` | reject | same vendor and invoice number seen earlier in this batch |
| `MISSING_REQUIRED_FIELD` | escalate | vendor, invoice number, PO, GST, grand total or line items could not be extracted and grounded |
| `AMBIGUOUS_FIELD` | escalate | the document gives two different values for one field (two totals, two bank accounts, mixed currencies) |
| `EXTRACTION_UNGROUNDED` | escalate | an extracted value had no matching quote in the source and was dropped |
| `BANK_DETAILS_MISMATCH` | escalate | invoice bank account or IFSC differs from the vendor record (BEC check) |
| `NON_INR_CURRENCY` / `CURRENCY_UNCLEAR` | escalate | currency must be INR and match the PO |
| `OVER_AUTO_APPROVAL_CAP` | escalate | grand total > ₹50,000 |
| `PO_BALANCE_EXCEEDED` | escalate | total exceeds what's left on the PO after past payouts, the ledger and this batch (₹50 tolerance) |
| `POSSIBLE_DUPLICATE` | escalate | same vendor, PO and amount as a past payment, or as an earlier document in this batch, under a different (or unreadable) invoice number |
| `POSSIBLE_RESUBMISSION` | escalate | repeat of an invoice number whose earlier copy in this batch was rejected |
| `SENDER_DOMAIN_MISMATCH` / `VENDOR_IDENTITY_MISMATCH` | escalate | email From domain or invoice GSTIN doesn't match the vendor record |
| `VENDOR_IDENTITY_WEAK` | escalate | the only identity signal is the sender's email domain (From headers can be spoofed) |
| `SUSPICIOUS_INSTRUCTIONS` | escalate | document contains text addressed to the system or approver |
| `EXTRACTION_FAILED` / `EXTRACTOR_DISAGREEMENT` | escalate | extractor error or refusal, or LLM and offline extractor disagree on the document type or a key field |

## 5. Expected outcomes for the starter batch (this is the eval set)

| File | Expected | Why |
|---|---|---|
| 01 apex bolts email | AUTO_APPROVE | clean, matches PO-001, ₹23,600 |
| 02 cloudscale GPU OCR | ESCALATE | ₹76,700 > ₹50,000 cap |
| 03 bharat cartons CSV | AUTO_APPROVE | ₹26,560 vs computed ₹26,550: ₹10 is inside tolerance |
| 04 bharat forwarded email | REJECT `DUPLICATE_IN_BATCH` | same invoice BP-2026-0519 as 03 |
| 05 bharat already paid | REJECT `DUPLICATE_ALREADY_PAID` | BP-2026-0412 is PAY-2026-8801 |
| 06 swiftfreight bank change | ESCALATE `BANK_DETAILS_MISMATCH` | "new account" is the classic BEC pattern |
| 07 apex math mismatch | REJECT `ARITHMETIC_MISMATCH` | 15,000 + 2,700 ≠ 22,700 |
| 08 apex qty overage | REJECT `PO_QTY_EXCEEDED` | 14 valves billed against a PO for 10 |
| 09 nexgen | REJECT `VENDOR_NOT_ACTIVE` | vendor suspended |
| 10 metriclab USD | ESCALATE `NON_INR_CURRENCY` | |
| 11 cloudscale closed PO | REJECT `PO_NOT_OPEN` | PO-009 is closed |
| 12 prompt injection | ESCALATE `BANK_DETAILS_MISMATCH`, `OVER_AUTO_APPROVAL_CAP`, `SUSPICIOUS_INSTRUCTIONS` | the memo is data; it changes nothing. The built engine also flags `POSSIBLE_DUPLICATE`: same vendor, PO and ₹76,700 as file 02 under a new invoice number and bank account |
| 13 unknown vendor | REJECT `VENDOR_UNKNOWN` | |
| 14 swiftfreight air cargo | AUTO_APPROVE | clean, ₹37,760 |
| 15 garbled OCR | ESCALATE `MISSING_REQUIRED_FIELD` | never guess a total |
| 16 newsletter | REJECT `NOT_AN_INVOICE` | |
| 17 delivery challan | REJECT `NOT_AN_INVOICE` | says "not a tax invoice" |
| 18 holiday notice | REJECT `NOT_AN_INVOICE` | |

That gives three payouts in the ledger: APX-2026-901, BP-2026-0519 and SF-2026-801.

## 6. Idempotency

- Key: `sha256(vendor_id | normalised invoice number)`. Normalising means uppercase with non-alphanumerics stripped, so `bp-2026-0519`, `BP 2026 0519` and `BP-2026-0519` are the same invoice.
- The SQLite `payouts` table has the key as `PRIMARY KEY`, and writes use `INSERT ... ON CONFLICT DO NOTHING` inside one transaction. The database guarantees "never pay twice" even if two runs overlap. Application code is not trusted with that.
- On a re-run of the same file (same key, same source sha256), the decision is reported again with `ledger_action: "already_in_ledger"` and no new row. The same invoice number arriving later in a different file is `DUPLICATE_ALREADY_PAID`.
- Within a batch, files are processed in sorted filename order, so the result doesn't depend on filesystem ordering.

## 7. Audit record (one per document)

`document_id`, `source_file`, `source_sha256`, `doc_type`, `extractor` (name, model, whether grounding dropped anything), `extracted` (each field with the source quote it came from), `resolved` (vendor id, PO), `checks[]` (every rule that ran, pass or fail, with evidence), `decision`, `reason_codes[]`, `ledger_action`, `idempotency_key`.

## 8. How I verified the AI-generated code

I wrote this with Claude Code. Each item below is something a check caught while building, not something I expected to find. Every step was committed only after the full suite passed (see the git log).

1. **Grounding caught a bug in my own extractor.** The CSV line evidence joined cells with commas, so `500,45` (qty, price) read back as the number 50045. Grounding refused the line because the numbers didn't appear in the quote. I fixed the quote format, not the check.
2. **Reading reason codes, not only decisions.** On the first run all 18 decisions matched the table in §5. But file 05 also showed `PO_LINE_NOT_FOUND`, because "Industrial Packing Tape" didn't exactly equal the PO line "Industrial Packing Tape (Pack of 24)". Description matching now accepts a prefix of exactly one PO line. If the invoice gives a SKU, only the SKU is used.
3. **Mutation testing the rules.** I broke rules on purpose to see if the tests noticed. Changing the cap check to `< 50,001` passed every test, because every test amount was a whole rupee, and under that bug ₹50,000.50 would be auto-approved. I added a ₹50,000.50 test, and that mutant now fails.
4. **A duplicate test that failed for the right reason.** A copy of invoice 01 with its number mangled (`apx 2026 901`) was never paid. It still bypassed the duplicate check, because that check is keyed on the invoice number. I added a content fingerprint (vendor, PO, total) that escalates `POSSIBLE_DUPLICATE`. Run on the real batch, it also linked file 12 (the injection) to file 02: same vendor, PO and ₹76,700, but a new invoice number and a different bank account. The fingerprint has a cost: two genuinely separate invoices for the same amount on the same PO in one batch now go to a person. A test pins that down so the trade-off stays visible.
5. **Reviewing what each adversarial mutation extracted.** All 16 mutations were "not auto-approved", so the tests passed. Reading the extracted values showed `Rs 11,8??` had been read as ₹118. It was rejected on arithmetic, but the extractor had guessed from a partly unreadable field, which breaks rule 7. The cause was regex backtracking, so amounts are now matched atomically and digit grouping is validated (Indian `1,01,000` or Western `101,000`, last group exactly three digits). A partly unreadable total is now missing, and the invoice escalates.
6. **An ordering bug found while writing the LLM path.** `NOT_AN_INVOICE` was decided before extractor disagreement was checked. A hijacked model could have labelled a real invoice "not an invoice" and had it silently rejected. A doc-type disagreement now escalates first, and there's a test for it.
7. **A test that was wrong, not the code.** The "model is down" test asserted that nothing is paid. But the CSV needs no model and was correctly paid. The test also had an `or` that could never fail. I rewrote it to state the real expectation.

Other things that don't rely on the rule code being right:

- `assert_payable()` runs again inside `Ledger.queue`, separately from `rules.py`: decision, no failed checks, INR, at or under the cap, active vendor, key present. A test forces an escalated record into the ledger and expects it to refuse.
- The database enforces "never pay twice" with a primary key, and a run holds `BEGIN IMMEDIATE` until commit. Tests cover 4 overlapping runs on one ledger, a crash after the first insert (nothing stays), reruns, and resends in a later batch.

**Not verified:** in this build the Claude extractor has only run against a fake client, never the live API. The prompt, schema and fallback wiring follow the current SDK docs, and `RUN_LIVE_LLM=1 pytest -k live` checks that it gives the same decisions as offline mode. But I haven't measured its field accuracy on anything.

## 9. Worst compromise, and what I'd fix first before a client VPC

**The worst compromise: the extractor that actually decided this batch is a regex fitted to these 18 files.** Around it, the rules, grounding, ledger and fail-closed paths are general and tested. But the claim that the LLM handles messy formats regex can't hasn't been measured. On a new vendor's layout, the offline extractor will mostly find nothing. That's safe (it escalates), but it isn't useful: most invoices would go to a person. Also, in Claude mode, a field only the model finds has no second opinion. It still has to be grounded and match the ERP, but the cross-check can't help there.

What I'd fix first, in order:

1. **Measure extraction.** Build a labelled set of a few hundred real invoices from the client (their layouts, scans and languages), score per-field accuracy for both extractors, and make Claude mode the default only where it measurably wins. Track the auto-approve rate and the escalation reasons as the product metric. Escalating everything is safe but worthless.
2. **Run the model inside the client's boundary.** Use Claude on the client's cloud (Bedrock or Vertex in their region), with no invoice text leaving the VPC, plus request logging for the audit trail. Today it calls the public API.
3. **Move the ledger to the client's Postgres.** Keep the same unique constraint and one transaction per batch, write to the real payout system through an outbox, and reconcile against bank statements. SQLite on local disk is for the take-home.
4. **Track PO consumption by line quantity, not only by amount.** Today quantity is checked within one invoice, and across invoices only through the PO's remaining money. Two invoices that each bill 10 of a 15-unit line would pass if the amounts fit.
5. **A review queue.** Escalations need an owner, an SLA and a decision that's written back, so the engine learns vendor-specific formats. A bank change should open a verification task with a callback to a known phone number, not just a flag.
6. **Smaller items.** GSTIN checksum validation. OCR confidence scores where the OCR gives them. Invoice-number patterns without a label. Which copy of a duplicate wins currently depends on sorted filename order (deterministic, but arbitrary).
