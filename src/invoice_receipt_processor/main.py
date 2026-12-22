"""CLI and FastAPI entrypoint for the invoice & receipt automation workflow."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException

from .connectors import fetch_gmail_attachments, fetch_google_drive_files
from .models import ProcessingStatus
from .pipeline import InvoicePipeline
from .samples import generate_sample_inbox


def build_pipeline(*, target: str | None = None, dry_run: bool | None = None) -> InvoicePipeline:
    load_dotenv()
    out_dir = Path(os.getenv("OUTPUT_DIR", "output"))
    acc_target = target or os.getenv("ACCOUNTING_TARGET", "qbo")
    threshold = float(os.getenv("CONFIDENCE_THRESHOLD", "0.85"))
    is_dry = dry_run if dry_run is not None else os.getenv("DRY_RUN", "true").lower() == "true"
    return InvoicePipeline(
        out_dir=out_dir,
        accounting_target=acc_target,
        confidence_threshold=threshold,
        dry_run=is_dry,
    )


app = FastAPI(title="Invoice & Receipt Automation API", version="0.1.0")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/review-queue")
def get_review_queue() -> list[dict[str, object]]:
    pipe = build_pipeline()
    try:
        return pipe.store.list_by_status(ProcessingStatus.NEEDS_REVIEW)
    finally:
        pipe.close()


@app.post("/review-queue/{doc_id}/approve")
def approve_doc(doc_id: str) -> dict[str, object]:
    pipe = build_pipeline()
    try:
        rec = pipe.approve_review(doc_id)
        return rec.model_dump()
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    finally:
        pipe.close()


@app.post("/retry-failed")
def retry_failed_api() -> list[dict[str, object]]:
    pipe = build_pipeline()
    try:
        return [r.model_dump() for r in pipe.retry_failed()]
    finally:
        pipe.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Invoice & Receipt Automation CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_gen = sub.add_parser("generate-samples", help="Create sample PDFs and receipt PNG for testing.")
    p_gen.add_argument("dir", type=Path, nargs="?", default=Path("sample_inbox"))

    p_proc = sub.add_parser("process", help="Process local inbox directory (optionally sync Gmail/Drive first).")
    p_proc.add_argument("dir", type=Path, nargs="?", default=Path("sample_inbox"))
    p_proc.add_argument("--accounting", choices=["qbo", "xero"], default=None)
    p_proc.add_argument("--live", action="store_true", help="Post to live accounting API instead of dry-run.")
    p_proc.add_argument("--sync-google", action="store_true", help="Pull new files from Gmail/Drive before processing.")

    p_rev = sub.add_parser("review", help="List or approve NEEDS_REVIEW documents.")
    p_rev.add_argument("--approve", help="Document ID to approve and export.")

    sub.add_parser("retry-failed", help="Retry previously failed documents.")

    args = parser.parse_args()
    load_dotenv()

    if args.cmd == "generate-samples":
        created = generate_sample_inbox(args.dir)
        print(f"Created {len(created)} sample file(s) in {args.dir.resolve()}:")
        for p in created:
            print(f"  - {p.name}")
        return 0

    if args.cmd == "process":
        if args.sync_google:
            token = os.getenv("GOOGLE_ACCESS_TOKEN", "").strip()
            if not token:
                raise SystemExit("GOOGLE_ACCESS_TOKEN is required for --sync-google.")
            drive_id = os.getenv("GOOGLE_DRIVE_FOLDER_ID", "").strip()
            gmail_q = os.getenv("GMAIL_QUERY", "").strip()
            if drive_id:
                fetch_google_drive_files(drive_id, args.dir, token)
            if gmail_q:
                fetch_gmail_attachments(gmail_q, args.dir, token)

        pipe = build_pipeline(target=args.accounting, dry_run=not args.live)
        try:
            records = pipe.process_directory(args.dir)
            for rec in records:
                ref = f" -> {rec.accounting_ref}" if rec.accounting_ref else ""
                why = f" ({'; '.join(rec.reasons)})" if rec.reasons else ""
                err = f" [ERROR: {rec.error}]" if rec.error else ""
                print(f"[{rec.status.value}] {rec.source_name}{ref}{why}{err}")
            print(f"\nAudit CSV: {(pipe.out_dir / 'sheets_log.csv').resolve()}")
            print(f"Review queue: {pipe.review_file.resolve()}")
        finally:
            pipe.close()
        return 0

    if args.cmd == "review":
        pipe = build_pipeline()
        try:
            if args.approve:
                rec = pipe.approve_review(args.approve)
                print(f"Approved {rec.doc_id} -> {rec.accounting_ref}")
            else:
                items = pipe.store.list_by_status(ProcessingStatus.NEEDS_REVIEW)
                print(f"Pending review items: {len(items)}")
                for item in items:
                    print(f"  {item['doc_id']} | {item['source_name']} | {item['reasons_json']}")
        finally:
            pipe.close()
        return 0

    if args.cmd == "retry-failed":
        pipe = build_pipeline()
        try:
            retried = pipe.retry_failed()
            print(f"Retried {len(retried)} failed document(s).")
        finally:
            pipe.close()
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
