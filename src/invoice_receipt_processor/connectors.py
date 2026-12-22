"""Connectors for Gmail, Google Drive, Google Sheets logging, QuickBooks Online, and Xero."""

from __future__ import annotations

import base64
import csv
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from .models import ExtractedDocument, ProcessRecord

SHEETS_HEADERS = [
    "processed_at_utc",
    "doc_id",
    "source_name",
    "status",
    "vendor",
    "invoice_number",
    "invoice_date",
    "due_date",
    "currency",
    "subtotal",
    "tax",
    "total",
    "confidence",
    "accounting_ref",
    "reasons",
    "error",
]


def build_qbo_bill_payload(doc: ExtractedDocument) -> dict[str, Any]:
    """Build an official QuickBooks Online REST v3 Bill payload."""
    lines: list[dict[str, Any]] = []
    if doc.line_items:
        for item in doc.line_items:
            lines.append(
                {
                    "Amount": item.amount,
                    "DetailType": "AccountBasedExpenseLineDetail",
                    "Description": item.description,
                    "AccountBasedExpenseLineDetail": {
                        "AccountRef": {"name": "Uncategorized Expense"},
                    },
                }
            )
    else:
        lines.append(
            {
                "Amount": doc.total or 0.0,
                "DetailType": "AccountBasedExpenseLineDetail",
                "Description": f"Invoice {doc.invoice_number or 'N/A'} from {doc.vendor or 'Vendor'}",
                "AccountBasedExpenseLineDetail": {"AccountRef": {"name": "Uncategorized Expense"}},
            }
        )

    payload: dict[str, Any] = {
        "VendorRef": {"name": doc.vendor or "Unknown Vendor"},
        "TxnDate": doc.invoice_date,
        "CurrencyRef": {"value": doc.currency},
        "Line": lines,
    }
    if doc.due_date:
        payload["DueDate"] = doc.due_date
    if doc.invoice_number:
        payload["DocNumber"] = doc.invoice_number[:21]
    return payload


def build_xero_bill_payload(doc: ExtractedDocument) -> dict[str, Any]:
    """Build an official Xero Accounting API v2 ACCPAY Invoice (bill) payload."""
    line_items = [
        {
            "Description": item.description,
            "Quantity": item.quantity,
            "UnitAmount": item.unit_price or item.amount,
            "AccountCode": "400",
        }
        for item in (doc.line_items or [])
    ] or [
        {
            "Description": f"Invoice {doc.invoice_number or 'N/A'}",
            "Quantity": 1.0,
            "UnitAmount": doc.total or 0.0,
            "AccountCode": "400",
        }
    ]
    return {
        "Type": "ACCPAY",
        "Contact": {"Name": doc.vendor or "Unknown Vendor"},
        "Date": doc.invoice_date,
        "DueDate": doc.due_date or doc.invoice_date,
        "InvoiceNumber": doc.invoice_number or "",
        "CurrencyCode": doc.currency,
        "Status": "DRAFT",
        "LineItems": line_items,
    }


class AccountingClient:
    """Create bills in QuickBooks Online or Xero, or save verified dry-run payloads locally."""

    def __init__(self, target: str, out_dir: Path, dry_run: bool = True) -> None:
        self.target = target.lower()
        self.payload_dir = out_dir / "accounting_payloads"
        self.payload_dir.mkdir(parents=True, exist_ok=True)
        self.dry_run = dry_run

    def create_bill(self, doc_id: str, doc: ExtractedDocument) -> str:
        payload = build_xero_bill_payload(doc) if self.target == "xero" else build_qbo_bill_payload(doc)
        payload_file = self.payload_dir / f"{doc_id}_{self.target}.json"
        payload_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")

        if self.dry_run:
            return f"DRY-{self.target.upper()}-{doc_id[:8]}"

        if self.target == "xero":
            token = os.getenv("XERO_ACCESS_TOKEN", "").strip()
            tenant_id = os.getenv("XERO_TENANT_ID", "").strip()
            if not token or not tenant_id:
                raise RuntimeError("Missing XERO_ACCESS_TOKEN or XERO_TENANT_ID for live Xero export.")
            resp = httpx.post(
                "https://api.xero.com/api.xro/2.0/Invoices",
                headers={"Authorization": f"Bearer {token}", "Xero-tenant-id": tenant_id},
                json={"Invoices": [payload]},
                timeout=30.0,
            )
            resp.raise_for_status()
            return resp.json()["Invoices"][0]["InvoiceID"]

        token = os.getenv("QBO_ACCESS_TOKEN", "").strip()
        realm_id = os.getenv("QBO_REALM_ID", "").strip()
        if not token or not realm_id:
            raise RuntimeError("Missing QBO_ACCESS_TOKEN or QBO_REALM_ID for live QBO export.")
        host = (
            "https://sandbox-quickbooks.api.intuit.com"
            if os.getenv("QBO_ENV", "sandbox").lower() == "sandbox"
            else "https://quickbooks.api.intuit.com"
        )
        resp = httpx.post(
            f"{host}/v3/company/{realm_id}/bill?minorversion=73",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            json=payload,
            timeout=30.0,
        )
        resp.raise_for_status()
        return str(resp.json()["Bill"]["Id"])


class SheetsLogger:
    """Append document processing logs to local CSV and optionally Google Sheets API."""

    def __init__(self, csv_path: Path) -> None:
        self.csv_path = csv_path
        self.csv_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.csv_path.exists():
            with self.csv_path.open("w", newline="", encoding="utf-8") as fh:
                csv.writer(fh).writerow(SHEETS_HEADERS)

    def append(self, record: ProcessRecord) -> None:
        ext = record.extracted
        row = [
            datetime.now(timezone.utc).isoformat(),
            record.doc_id,
            record.source_name,
            record.status.value,
            ext.vendor if ext else "",
            ext.invoice_number if ext else "",
            ext.invoice_date if ext else "",
            ext.due_date if ext else "",
            ext.currency if ext else "",
            f"{ext.subtotal:.2f}" if ext and ext.subtotal is not None else "",
            f"{ext.tax:.2f}" if ext else "",
            f"{ext.total:.2f}" if ext and ext.total is not None else "",
            f"{ext.confidence:.2f}" if ext else "",
            record.accounting_ref or "",
            "; ".join(record.reasons),
            record.error or "",
        ]
        with self.csv_path.open("a", newline="", encoding="utf-8") as fh:
            csv.writer(fh).writerow(row)

        sheet_id = os.getenv("GOOGLE_SHEETS_ID", "").strip()
        token = os.getenv("GOOGLE_ACCESS_TOKEN", "").strip()
        if sheet_id and token:
            sheet_range = os.getenv("GOOGLE_SHEETS_RANGE", "Processed!A1").strip()
            httpx.post(
                f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values/{sheet_range}:append",
                params={"valueInputOption": "USER_ENTERED"},
                headers={"Authorization": f"Bearer {token}"},
                json={"values": [row]},
                timeout=15.0,
            ).raise_for_status()


def fetch_google_drive_files(folder_id: str, dest_dir: Path, token: str) -> list[Path]:
    """Download new PDF/image files from a Google Drive folder using OAuth2 Bearer token."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    resp = httpx.get(
        "https://www.googleapis.com/drive/v3/files",
        params={"q": f"'{folder_id}' in parents and trashed = false", "fields": "files(id,name,mimeType)"},
        headers={"Authorization": f"Bearer {token}"},
        timeout=20.0,
    )
    resp.raise_for_status()
    downloaded: list[Path] = []
    for item in resp.json().get("files", []):
        out_path = dest_dir / item["name"]
        if out_path.exists():
            continue
        blob = httpx.get(
            f"https://www.googleapis.com/drive/v3/files/{item['id']}",
            params={"alt": "media"},
            headers={"Authorization": f"Bearer {token}"},
            timeout=30.0,
        )
        blob.raise_for_status()
        out_path.write_bytes(blob.content)
        downloaded.append(out_path)
    return downloaded


def fetch_gmail_attachments(query: str, dest_dir: Path, token: str, max_messages: int = 10) -> list[Path]:
    """Download invoice/receipt attachments from matching Gmail messages."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    resp = httpx.get(
        "https://gmail.googleapis.com/gmail/v1/users/me/messages",
        params={"q": query, "maxResults": max_messages},
        headers={"Authorization": f"Bearer {token}"},
        timeout=20.0,
    )
    resp.raise_for_status()
    saved: list[Path] = []
    for msg_ref in resp.json().get("messages", []):
        msg = httpx.get(
            f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{msg_ref['id']}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=20.0,
        )
        msg.raise_for_status()
        for part in msg.json().get("payload", {}).get("parts", []):
            filename = part.get("filename")
            att_id = (part.get("body") or {}).get("attachmentId")
            if not filename or not att_id:
                continue
            att = httpx.get(
                f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{msg_ref['id']}/attachments/{att_id}",
                headers={"Authorization": f"Bearer {token}"},
                timeout=20.0,
            )
            att.raise_for_status()
            raw = base64.urlsafe_b64decode(att.json()["data"])
            target = dest_dir / f"{msg_ref['id'][:8]}_{filename}"
            target.write_bytes(raw)
            saved.append(target)
    return saved
