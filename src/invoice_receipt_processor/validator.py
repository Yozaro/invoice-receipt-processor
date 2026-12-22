"""Validation rules for flagging incomplete, low-confidence, or mathematically inconsistent invoices."""

from __future__ import annotations

from .models import ExtractedDocument, ValidationResult


def validate_document(doc: ExtractedDocument, confidence_threshold: float = 0.85) -> ValidationResult:
    """Validate required fields, extraction confidence, and arithmetic consistency."""
    reasons: list[str] = []

    if doc.confidence < confidence_threshold:
        reasons.append(f"Low OCR/AI confidence ({doc.confidence:.2f} < {confidence_threshold:.2f})")

    if not doc.vendor or not doc.vendor.strip():
        reasons.append("Missing vendor name")
    if not doc.invoice_date:
        reasons.append("Missing invoice date")
    if doc.total is None or doc.total <= 0:
        reasons.append("Missing or non-positive total amount")
    if not doc.currency:
        reasons.append("Missing currency code")

    if doc.line_items and doc.subtotal is not None:
        lines_sum = round(sum(item.amount for item in doc.line_items), 2)
        if abs(lines_sum - doc.subtotal) > 0.02:
            reasons.append(f"Line items sum ({lines_sum:.2f}) != subtotal ({doc.subtotal:.2f})")

    if doc.subtotal is not None and doc.total is not None:
        expected_total = round(doc.subtotal + doc.tax, 2)
        if abs(expected_total - doc.total) > 0.02:
            reasons.append(f"Subtotal ({doc.subtotal:.2f}) + Tax ({doc.tax:.2f}) != Total ({doc.total:.2f})")

    return ValidationResult(is_valid=len(reasons) == 0, reasons=reasons)
