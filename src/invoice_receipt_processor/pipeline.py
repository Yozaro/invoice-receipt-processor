"""End-to-end invoice & receipt pipeline: extract, deduplicate, validate, route, log, and retry."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .connectors import AccountingClient, SheetsLogger
from .extractor import IMAGE_EXTS, extract_document
from .models import ExtractedDocument, ProcessingStatus, ProcessRecord
from .store import StateStore, build_business_key
from .validator import validate_document

SUPPORTED_EXTS = {".pdf", ".txt"} | IMAGE_EXTS


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class InvoicePipeline:
    """Orchestrates document ingestion, deduplication, human review flagging, and accounting posting."""

    def __init__(
        self,
        *,
        out_dir: Path,
        accounting_target: str = "qbo",
        confidence_threshold: float = 0.85,
        dry_run: bool = True,
    ) -> None:
        self.out_dir = out_dir
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.confidence_threshold = confidence_threshold
        self.store = StateStore(out_dir / "state.db")
        self.accounting = AccountingClient(accounting_target, out_dir, dry_run=dry_run)
        self.sheets = SheetsLogger(out_dir / "sheets_log.csv")
        self.review_file = out_dir / "review_queue.json"
        self.error_file = out_dir / "errors.json"

    def close(self) -> None:
        self.store.close()

    def process_file(self, path: Path, *, is_retry: bool = False) -> ProcessRecord:
        """Process a single invoice or receipt file through the full pipeline."""
        file_hash = sha256_file(path)
        doc_id = f"{file_hash[:12]}-{path.stem[:24]}"

        try:
            dup_hash = self.store.find_duplicate(file_hash)
            if dup_hash and not is_retry:
                rec = ProcessRecord(
                    doc_id=doc_id,
                    source_name=path.name,
                    file_sha256=file_hash,
                    status=ProcessingStatus.DUPLICATE,
                    reasons=[dup_hash["reason"]],
                )
                self.sheets.append(rec)
                return rec

            extracted = extract_document(path)
            bkey = build_business_key(extracted)
            dup_bkey = self.store.find_duplicate("", bkey) if bkey and not is_retry else None
            if dup_bkey:
                rec = ProcessRecord(
                    doc_id=doc_id,
                    source_name=path.name,
                    file_sha256=file_hash,
                    status=ProcessingStatus.DUPLICATE,
                    reasons=[dup_bkey["reason"]],
                    extracted=extracted,
                )
                self.sheets.append(rec)
                return rec

            validation = validate_document(extracted, self.confidence_threshold)
            if not validation.is_valid:
                self.store.upsert(
                    doc_id=doc_id,
                    source_path=str(path.resolve()),
                    source_name=path.name,
                    file_sha256=file_hash,
                    business_key=bkey,
                    status=ProcessingStatus.NEEDS_REVIEW,
                    reasons=validation.reasons,
                    extracted=extracted,
                    increment_retry=is_retry,
                )
                rec = ProcessRecord(
                    doc_id=doc_id,
                    source_name=path.name,
                    file_sha256=file_hash,
                    status=ProcessingStatus.NEEDS_REVIEW,
                    reasons=validation.reasons,
                    extracted=extracted,
                )
                self.sheets.append(rec)
                return rec

            acc_ref = self.accounting.create_bill(doc_id, extracted)
            status = ProcessingStatus.DRY_RUN if self.accounting.dry_run else ProcessingStatus.POSTED
            self.store.upsert(
                doc_id=doc_id,
                source_path=str(path.resolve()),
                source_name=path.name,
                file_sha256=file_hash,
                business_key=bkey,
                status=status,
                reasons=[],
                extracted=extracted,
                accounting_ref=acc_ref,
                increment_retry=is_retry,
            )
            rec = ProcessRecord(
                doc_id=doc_id,
                source_name=path.name,
                file_sha256=file_hash,
                status=status,
                extracted=extracted,
                accounting_ref=acc_ref,
            )
            self.sheets.append(rec)
            return rec

        except Exception as exc:  # noqa: BLE001 - capture per-document failures into dead-letter retry state
            self.store.upsert(
                doc_id=doc_id,
                source_path=str(path.resolve()),
                source_name=path.name,
                file_sha256=file_hash,
                business_key="",
                status=ProcessingStatus.FAILED,
                reasons=[],
                extracted=None,
                error=str(exc),
                increment_retry=is_retry,
            )
            rec = ProcessRecord(
                doc_id=doc_id,
                source_name=path.name,
                file_sha256=file_hash,
                status=ProcessingStatus.FAILED,
                error=str(exc),
            )
            self.sheets.append(rec)
            return rec

    def process_directory(self, input_dir: Path) -> list[ProcessRecord]:
        """Process all supported PDFs, images, and text documents in input_dir."""
        files = sorted(p for p in input_dir.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS)
        records = [self.process_file(f) for f in files]
        self._sync_queues()
        return records

    def approve_review(self, doc_id: str) -> ProcessRecord:
        """Approve a flagged NEEDS_REVIEW item and export its bill to accounting."""
        row = self.store.get_doc(doc_id)
        if not row or row["status"] != ProcessingStatus.NEEDS_REVIEW.value:
            raise ValueError(f"Document {doc_id} is not in NEEDS_REVIEW state.")
        extracted = ExtractedDocument.model_validate_json(row["extracted_json"])
        acc_ref = self.accounting.create_bill(doc_id, extracted)
        status = ProcessingStatus.DRY_RUN if self.accounting.dry_run else ProcessingStatus.POSTED
        self.store.upsert(
            doc_id=doc_id,
            source_path=row["source_path"],
            source_name=row["source_name"],
            file_sha256=row["file_sha256"],
            business_key=row["business_key"],
            status=status,
            reasons=["Human approved"],
            extracted=extracted,
            accounting_ref=acc_ref,
        )
        rec = ProcessRecord(
            doc_id=doc_id,
            source_name=row["source_name"],
            file_sha256=row["file_sha256"],
            status=status,
            reasons=["Human approved"],
            extracted=extracted,
            accounting_ref=acc_ref,
        )
        self.sheets.append(rec)
        self._sync_queues()
        return rec

    def retry_failed(self) -> list[ProcessRecord]:
        """Retry all items currently recorded as FAILED."""
        results: list[ProcessRecord] = []
        for row in self.store.list_by_status(ProcessingStatus.FAILED):
            path = Path(row["source_path"])
            if path.exists():
                results.append(self.process_file(path, is_retry=True))
        self._sync_queues()
        return results

    def _sync_queues(self) -> None:
        reviews = [
            {
                "doc_id": r["doc_id"],
                "source_name": r["source_name"],
                "reasons": json.loads(r["reasons_json"]),
                "extracted": json.loads(r["extracted_json"]) if r["extracted_json"] else None,
            }
            for r in self.store.list_by_status(ProcessingStatus.NEEDS_REVIEW)
        ]
        errors = [
            {
                "doc_id": r["doc_id"],
                "source_name": r["source_name"],
                "retry_count": r["retry_count"],
                "error": r["error"],
            }
            for r in self.store.list_by_status(ProcessingStatus.FAILED)
        ]
        self.review_file.write_text(json.dumps(reviews, indent=2), encoding="utf-8")
        self.error_file.write_text(json.dumps(errors, indent=2), encoding="utf-8")
