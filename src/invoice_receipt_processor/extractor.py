"""PDF and image invoice/receipt extraction with optional LLM vision API and zero-cost PDF parser."""

from __future__ import annotations

import base64
import json
import os
import re
from pathlib import Path

import httpx
from pypdf import PdfReader

from .models import ExtractedDocument, LineItem

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff"}

EXTRACTION_PROMPT = """Extract invoice or receipt data strictly as JSON with keys:
vendor (string|null), invoice_number (string|null), invoice_date (YYYY-MM-DD|null),
due_date (YYYY-MM-DD|null), currency (3-letter code e.g. USD),
line_items (list of {description, quantity, unit_price, amount}),
subtotal (number|null), tax (number), total (number|null), confidence (0.0-1.0)."""


def extract_pdf_text(path: Path) -> str:
    """Extract plain text from all pages of a PDF file."""
    reader = PdfReader(str(path))
    return "\n".join(page.extract_text() or "" for page in reader.pages).strip()


def _parse_amount(raw: str | None) -> float | None:
    if not raw:
        return None
    cleaned = re.sub(r"[^0-9.\-]", "", raw)
    try:
        return round(float(cleaned), 2)
    except ValueError:
        return None


def _match_field(text: str, pattern: str) -> str | None:
    m = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
    return m.group(1).strip() if m else None


def parse_text_heuristically(text: str) -> ExtractedDocument:
    """Deterministic parser for digital invoices/receipts when no LLM API key is configured."""
    vendor = _match_field(text, r"^Vendor:\s*(.+)$") or _match_field(text, r"^From:\s*(.+)$")
    inv_no = _match_field(text, r"^Invoice(?:\s*(?:Number|No\.?|#)):\s*([A-Za-z0-9\-_/]+)$")
    inv_date = _match_field(text, r"^(?:Invoice\s*)?Date:\s*(\d{4}-\d{2}-\d{2})$")
    due_date = _match_field(text, r"^Due\s*Date:\s*(\d{4}-\d{2}-\d{2})$")
    currency = _match_field(text, r"^Currency:\s*([A-Z]{3})$") or "USD"

    subtotal = _parse_amount(_match_field(text, r"^Subtotal:\s*\$?([0-9,]+\.\d{2})"))
    tax = _parse_amount(_match_field(text, r"^Tax:\s*\$?([0-9,]+\.\d{2})")) or 0.0
    total = _parse_amount(_match_field(text, r"^Total:\s*\$?([0-9,]+\.\d{2})"))
    explicit_conf = _match_field(text, r"^OCR_Confidence:\s*([0-9.]+)$")

    line_items: list[LineItem] = []
    for line in text.splitlines():
        m = re.match(
            r"^-\s*(.+?)\s*\|\s*qty:\s*([0-9.]+)\s*\|\s*unit:\s*\$?([0-9,]+\.\d{2})\s*\|\s*amount:\s*\$?([0-9,]+\.\d{2})$",
            line.strip(),
            re.IGNORECASE,
        )
        if m:
            line_items.append(
                LineItem(
                    description=m.group(1).strip(),
                    quantity=float(m.group(2)),
                    unit_price=float(m.group(3).replace(",", "")),
                    amount=float(m.group(4).replace(",", "")),
                )
            )

    if explicit_conf is not None:
        confidence = min(1.0, max(0.0, float(explicit_conf)))
    elif vendor and inv_date and total is not None:
        confidence = 0.95
    elif vendor or total is not None:
        confidence = 0.65
    else:
        confidence = 0.25

    return ExtractedDocument(
        vendor=vendor,
        invoice_number=inv_no,
        invoice_date=inv_date,
        due_date=due_date,
        currency=currency,
        line_items=line_items,
        subtotal=subtotal,
        tax=tax,
        total=total,
        confidence=confidence,
        extraction_source="pdf-heuristic",
    )


def call_llm_extractor(
    *,
    text: str | None = None,
    image_path: Path | None = None,
    api_key: str,
    model: str,
    base_url: str,
) -> ExtractedDocument:
    """Call an OpenAI-compatible chat/vision endpoint to extract structured invoice JSON."""
    content: list[dict[str, object]] = [{"type": "text", "text": EXTRACTION_PROMPT}]
    if text:
        content.append({"type": "text", "text": f"Document text:\n{text[:12000]}"})
    if image_path:
        mime = "image/png" if image_path.suffix.lower() == ".png" else "image/jpeg"
        b64 = base64.b64encode(image_path.read_bytes()).decode("ascii")
        content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})

    resp = httpx.post(
        f"{base_url.rstrip('/')}/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={
            "model": model,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "user", "content": content}],
            "temperature": 0,
        },
        timeout=45.0,
    )
    resp.raise_for_status()
    raw_json = resp.json()["choices"][0]["message"]["content"]
    parsed = json.loads(raw_json)
    parsed["extraction_source"] = f"llm:{model}"
    return ExtractedDocument.model_validate(parsed)


def extract_document(path: Path) -> ExtractedDocument:
    """Extract structured invoice/receipt fields from a PDF, image, or text file."""
    suffix = path.suffix.lower()
    api_key = os.getenv("LLM_API_KEY", "").strip()
    model = os.getenv("LLM_MODEL", "gpt-4o-mini").strip()
    base_url = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").strip()

    if suffix == ".pdf":
        text = extract_pdf_text(path)
        if api_key and text:
            return call_llm_extractor(text=text, api_key=api_key, model=model, base_url=base_url)
        if not text:
            return ExtractedDocument(confidence=0.20, extraction_source="scanned-pdf-needs-ocr")
        return parse_text_heuristically(text)

    if suffix in IMAGE_EXTS:
        if api_key:
            return call_llm_extractor(image_path=path, api_key=api_key, model=model, base_url=base_url)
        return ExtractedDocument(confidence=0.25, extraction_source="image-needs-llm-ocr")

    text = path.read_text(encoding="utf-8", errors="replace")
    if api_key:
        return call_llm_extractor(text=text, api_key=api_key, model=model, base_url=base_url)
    return parse_text_heuristically(text)
