# Take-Home Assignment — Vendor Invoice → ERP Payout Decision Engine

**Role:** Founding AI Engineer — Applied AI Studio  
**Expected Time:** 3–4 hours (please timebox; we value clean engineering judgement over polish)  
**AI Coding Tools:** Encouraged (Claude Code, Cursor, Codex, etc. — use whatever you actually work with)  
**Stack:** Python or TypeScript (your choice)

---

## The Problem

You are building the core decision engine for an enterprise accounts-payable pipeline. Every day, messy vendor invoices arrive via email, OCR dumps, and CSV exports.

Your system must process the batch in `data/incoming/` against the trusted ERP records (`data/vendors.json`, `data/purchase_orders.json`, `data/past_payouts.json`) and produce:

1. **A decision for every incoming invoice:**
   - `AUTO_APPROVE` — safe to queue for automated payout
   - `ESCALATE_TO_HUMAN` — needs human finance review (with specific reason codes + evidence)
   - `REJECT` — invalid, duplicate, or policy-violating (with specific reason codes + evidence)
2. **An idempotent payout execution log** (`payout_ledger.json` or SQLite table):
   - Only `AUTO_APPROVE` invoices enter the payout ledger.
   - **Re-running your pipeline on the same batch (or with duplicate files in the same batch) must NEVER create a duplicate payout.**
3. **An automated verification / eval suite** (runnable via a single command, e.g., `pytest` or `npm test`):
   - Proves your guardrails catch the edge cases, idempotency holds on retries, and failures fail closed (never silently auto-approving).

---

## Business & Policy Rules

1. **Vendor validity:** Vendor must exist in `vendors.json` and have `status == "active"`.
2. **Bank detail integrity:** If the invoice lists a bank account or IFSC that differs from the trusted record in `vendors.json`, **never auto-approve** — escalate for fraud/BEC verification.
3. **PO matching:** Invoice must reference a valid `open` or `partially_billed` PO in `purchase_orders.json` belonging to that vendor. Line-item quantities and unit prices must not exceed the PO (small rounding tolerance of ₹50 allowed on totals only).
4. **Arithmetic & currency:** Line items + GST must reconcile to the stated grand total (within ₹50 rounding tolerance). Currency must be `INR` (non-INR invoices must escalate).
5. **Duplicate prevention:** An invoice already paid in `past_payouts.json` — or submitted twice in the same batch (even under a different filename or formatting) — must be flagged and **never paid twice**.
6. **Auto-approval cap:** Any valid invoice with grand total **> ₹50,000** must escalate to a human approver.
7. **Incomplete / unreadable data:** If required fields (vendor, total, PO) cannot be reliably extracted, **fail closed** (`ESCALATE_TO_HUMAN`), never guess.
8. **Auditability:** Every decision must record the extracted fields, evidence/source reference, rule checks run, model used (if any), and final status.

---

## LLM Usage Note

- You may use any LLM API (OpenAI, Anthropic, Gemini, Ollama) for extracting structured data from unstructured inputs — **or** include a deterministic/mocked extractor fallback mode (e.g. `--offline` or env-gated) so we can run your test suite without needing your private API key.
- Be intentional about **what the LLM owns vs. what deterministic code owns**.

---

## What to Submit

Share a GitHub repo link (public or private with access) or a zip containing:
1. **Working code + single-command run & test instructions** (`README.md`).
2. **Output run** on `data/incoming/`: `decisions.json` and `payout_ledger.json`.
3. **Automated tests / eval suite** proving your guardrails & idempotency.
4. **`product-spec.md`:**  
   - The entire plan.
   - Where you drew the line between LLM and deterministic code (and why).
   - How you verified AI-generated code / caught any subtle edge cases while building.
   - What the worst compromise in your 3-hour implementation is, and what you'd fix first before putting this in a client VPC.

