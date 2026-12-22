"""Automated tests covering extraction, deduplication, math/confidence review, QBO/Xero export, and retries."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from invoice_receipt_processor.models import ProcessingStatus
from invoice_receipt_processor.pipeline import InvoicePipeline
from invoice_receipt_processor.samples import generate_sample_inbox, write_text_pdf


def test_end_to_end_sample_pipeline(tmp_path: Path):
    inbox = tmp_path / "inbox"
    out_dir = tmp_path / "out"
    generate_sample_inbox(inbox)

    pipe = InvoicePipeline(out_dir=out_dir, accounting_target="qbo", dry_run=True)
    try:
        records = pipe.process_directory(inbox)
        by_name = {r.source_name: r for r in records}

        assert by_name["01_acme_cloud_inv1042.pdf"].status == ProcessingStatus.DRY_RUN
        assert by_name["01_acme_cloud_inv1042.pdf"].accounting_ref.startswith("DRY-QBO-")
        assert by_name["02_acme_cloud_inv1042_forwarded.pdf"].status == ProcessingStatus.DUPLICATE
        assert by_name["03_harbor_supplies_mismatch.pdf"].status == ProcessingStatus.NEEDS_REVIEW
        assert any("Subtotal" in r for r in by_name["03_harbor_supplies_mismatch.pdf"].reasons)
        assert by_name["04_blurry_cafe_receipt.png"].status == ProcessingStatus.NEEDS_REVIEW

        # Verify QBO payload JSON and CSV log were written
        payload_files = list((out_dir / "accounting_payloads").glob("*_qbo.json"))
        assert len(payload_files) == 1
        payload = json.loads(payload_files[0].read_text(encoding="utf-8"))
        assert payload["VendorRef"]["name"] == "Acme Cloud Services LLC"
        assert payload["DocNumber"] == "INV-1042"

        with (out_dir / "sheets_log.csv").open(encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        assert len(rows) == 4

        # Human approval promotes flagged item to DRY_RUN accounting export
        review_doc_id = by_name["03_harbor_supplies_mismatch.pdf"].doc_id
        approved = pipe.approve_review(review_doc_id)
        assert approved.status == ProcessingStatus.DRY_RUN
    finally:
        pipe.close()


def test_xero_export_and_retry_recovery(tmp_path: Path, monkeypatch):
    inbox = tmp_path / "inbox"
    out_dir = tmp_path / "out"
    inbox.mkdir()

    pdf = inbox / "valid_xero.pdf"
    write_text_pdf(
        pdf,
        [
            "Vendor: Northwind Logistics",
            "Invoice Number: NW-55",
            "Invoice Date: 2026-12-21",
            "Currency: EUR",
            "Subtotal: $200.00",
            "Tax: $20.00",
            "Total: $220.00",
        ],
    )

    pipe = InvoicePipeline(out_dir=out_dir, accounting_target="xero", dry_run=False)
    try:
        # Missing XERO_ACCESS_TOKEN triggers FAILED status cleanly
        monkeypatch.delenv("XERO_ACCESS_TOKEN", raising=False)
        rec_fail = pipe.process_file(pdf)
        assert rec_fail.status == ProcessingStatus.FAILED
        assert "XERO_ACCESS_TOKEN" in (rec_fail.error or "")

        # Switching to dry_run simulates credential fix and verifies retry_failed recovers
        pipe.accounting.dry_run = True
        retried = pipe.retry_failed()
        assert len(retried) == 1
        assert retried[0].status == ProcessingStatus.DRY_RUN
        assert retried[0].accounting_ref.startswith("DRY-XERO-")
    finally:
        pipe.close()
