"""Typed schemas for invoice and receipt extraction, validation, and accounting export."""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field


class ProcessingStatus(str, Enum):
    POSTED = "POSTED"
    DRY_RUN = "DRY_RUN"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    DUPLICATE = "DUPLICATE"
    FAILED = "FAILED"


class LineItem(BaseModel):
    description: str
    quantity: float = 1.0
    unit_price: float = 0.0
    amount: float


class ExtractedDocument(BaseModel):
    vendor: str | None = None
    invoice_number: str | None = None
    invoice_date: str | None = None
    due_date: str | None = None
    currency: str = "USD"
    line_items: list[LineItem] = Field(default_factory=list)
    subtotal: float | None = None
    tax: float = 0.0
    total: float | None = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    extraction_source: str = "heuristic"


class ValidationResult(BaseModel):
    is_valid: bool
    reasons: list[str] = Field(default_factory=list)


class ProcessRecord(BaseModel):
    doc_id: str
    source_name: str
    file_sha256: str
    status: ProcessingStatus
    reasons: list[str] = Field(default_factory=list)
    extracted: ExtractedDocument | None = None
    accounting_ref: str | None = None
    error: str | None = None
