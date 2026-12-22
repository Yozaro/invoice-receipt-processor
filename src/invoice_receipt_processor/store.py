"""SQLite state store for two-tier duplicate detection, human review queue, and error retries."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import ExtractedDocument, ProcessingStatus


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_token(value: str | None) -> str:
    """Normalize vendor names or invoice numbers for reliable composite matching."""
    if not value:
        return ""
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def build_business_key(doc: ExtractedDocument) -> str:
    """Build a normalized composite dedup key from vendor, invoice number, total, and date."""
    vendor = normalize_token(doc.vendor)
    inv_no = normalize_token(doc.invoice_number)
    total = f"{doc.total:.2f}" if doc.total is not None else ""
    inv_date = (doc.invoice_date or "").strip()
    if vendor and inv_no:
        return f"inv:{vendor}|{inv_no}"
    if vendor and total and inv_date:
        return f"rcpt:{vendor}|{inv_date}|{total}"
    return ""


class StateStore:
    """Persistent SQLite ledger tracking processed hashes, business keys, reviews, and failures."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path))
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS documents (
                doc_id TEXT PRIMARY KEY,
                source_path TEXT NOT NULL,
                source_name TEXT NOT NULL,
                file_sha256 TEXT NOT NULL,
                business_key TEXT NOT NULL,
                status TEXT NOT NULL,
                reasons_json TEXT NOT NULL,
                extracted_json TEXT,
                accounting_ref TEXT,
                error TEXT,
                retry_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
            """
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_sha256 ON documents(file_sha256)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_bkey ON documents(business_key)")
        self._conn.commit()

    def find_duplicate(self, file_sha256: str, business_key: str = "") -> dict[str, Any] | None:
        """Check exact file hash first, then normalized vendor/invoice-number composite key."""
        row = self._conn.execute(
            "SELECT doc_id, source_name, status FROM documents "
            "WHERE file_sha256 = ? AND status IN ('POSTED', 'DRY_RUN', 'NEEDS_REVIEW') LIMIT 1",
            (file_sha256,),
        ).fetchone()
        if row:
            return {"reason": f"Exact file hash match with {row['source_name']} ({row['doc_id']})", "row": dict(row)}

        if business_key:
            row = self._conn.execute(
                "SELECT doc_id, source_name, status FROM documents "
                "WHERE business_key = ? AND status IN ('POSTED', 'DRY_RUN', 'NEEDS_REVIEW') LIMIT 1",
                (business_key,),
            ).fetchone()
            if row:
                return {"reason": f"Business key '{business_key}' already logged in {row['source_name']}", "row": dict(row)}
        return None

    def upsert(
        self,
        *,
        doc_id: str,
        source_path: str,
        source_name: str,
        file_sha256: str,
        business_key: str,
        status: ProcessingStatus,
        reasons: list[str],
        extracted: ExtractedDocument | None,
        accounting_ref: str | None = None,
        error: str | None = None,
        increment_retry: bool = False,
    ) -> None:
        """Insert or update document processing state."""
        existing = self._conn.execute("SELECT retry_count FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
        retry_count = (existing["retry_count"] + 1 if increment_retry else existing["retry_count"]) if existing else 0
        self._conn.execute(
            """
            INSERT INTO documents (
                doc_id, source_path, source_name, file_sha256, business_key,
                status, reasons_json, extracted_json, accounting_ref, error, retry_count, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(doc_id) DO UPDATE SET
                status=excluded.status,
                business_key=excluded.business_key,
                reasons_json=excluded.reasons_json,
                extracted_json=excluded.extracted_json,
                accounting_ref=excluded.accounting_ref,
                error=excluded.error,
                retry_count=excluded.retry_count,
                updated_at=excluded.updated_at
            """,
            (
                doc_id,
                source_path,
                source_name,
                file_sha256,
                business_key,
                status.value,
                json.dumps(reasons),
                extracted.model_dump_json() if extracted else None,
                accounting_ref,
                error,
                retry_count,
                _utc_now(),
            ),
        )
        self._conn.commit()

    def list_by_status(self, status: ProcessingStatus) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM documents WHERE status = ? ORDER BY updated_at DESC", (status.value,)
        ).fetchall()
        return [dict(r) for r in rows]

    def get_doc(self, doc_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
        return dict(row) if row else None

    def close(self) -> None:
        self._conn.close()
