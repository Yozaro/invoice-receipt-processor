# Invoice & Receipt Automation Processor

End-to-end Python pipeline that ingests invoices/receipts from Gmail, Google Drive, or a local inbox, extracts structured fields, catches duplicate invoices, flags low-confidence/math-mismatch items for human review, logs every document to Google Sheets (and `output/sheets_log.csv`), and creates Bills in QuickBooks Online or Xero.

## Architecture

1. **Ingestion (`connectors.py`):** Polls Gmail attachments (`Gmail API v1`), Google Drive folder (`Drive API v3`), or a local directory.
2. **Extraction (`extractor.py`):** Uses `pypdf` for digital PDFs with an OpenAI-compatible/Gemini Vision extractor (`LLM_API_KEY`) for scanned PDFs and receipt photos, plus a zero-cost deterministic parser fallback.
3. **Deduplication (`store.py`):** Two-tier SQLite ledger checking (a) exact file SHA-256 hash and (b) normalized `(vendor, invoice_number)` or `(vendor, invoice_date, total)`.
4. **Validation & Review (`validator.py`, `pipeline.py`):** Checks required fields, confidence threshold (`CONFIDENCE_THRESHOLD=0.85`), line-item sum, and `subtotal + tax == total`. Uncertain documents stop in `NEEDS_REVIEW` (`output/review_queue.json` + FastAPI `/review-queue`) instead of posting bad accounting data.
5. **Accounting & Logging (`connectors.py`):** Builds official QuickBooks Online v3 `Bill` or Xero v2 `ACCPAY` `Invoice` payloads, appends every run to Google Sheets + `output/sheets_log.csv`, and tracks errors in `output/errors.json` for `retry-failed`.

## Quick Start

```powershell
cp .env.example .env
uv sync

# Generate 4 sample files (clean invoice, duplicate, math mismatch, receipt photo)
uv run python -m invoice_receipt_processor.main generate-samples sample_inbox

# Run pipeline in safe dry-run mode (generates QBO payloads + CSV + review queue)
uv run python -m invoice_receipt_processor.main process sample_inbox --accounting qbo

# Inspect review queue & retry failed items
uv run python -m invoice_receipt_processor.main review
uv run python -m invoice_receipt_processor.main retry-failed
```

## Verify Tests

```powershell
uv run pytest -q
```
