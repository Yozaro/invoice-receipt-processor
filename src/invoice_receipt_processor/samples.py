"""Generate realistic sample invoice PDFs and photo receipts for testing."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def write_text_pdf(path: Path, lines: list[str]) -> None:
    """Write a valid single-page PDF 1.4 containing the given text lines."""
    stream_cmds = ["BT", "/F1 11 Tf", "50 760 Td", "15 TL"]
    for idx, line in enumerate(lines):
        prefix = "" if idx == 0 else "T* "
        stream_cmds.append(f"{prefix}({_pdf_escape(line)}) Tj")
    stream_cmds.append("ET")
    stream = "\n".join(stream_cmds).encode("latin-1")

    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n",
        f"4 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]

    pdf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(pdf))
        pdf.extend(obj)
    xref_pos = len(pdf)
    pdf.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        pdf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    pdf.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    path.write_bytes(bytes(pdf))


def generate_sample_inbox(target_dir: Path) -> list[Path]:
    """Create 4 test documents covering clean, duplicate, math-mismatch, and photo-OCR paths."""
    target_dir.mkdir(parents=True, exist_ok=True)
    created: list[Path] = []

    p1 = target_dir / "01_acme_cloud_inv1042.pdf"
    write_text_pdf(
        p1,
        [
            "Vendor: Acme Cloud Services LLC",
            "Invoice Number: INV-1042",
            "Invoice Date: 2026-12-18",
            "Due Date: 2027-01-17",
            "Currency: USD",
            "- Managed GPU Cluster | qty: 1 | unit: $400.00 | amount: $400.00",
            "- Bandwidth Overage | qty: 2 | unit: $25.00 | amount: $50.00",
            "Subtotal: $450.00",
            "Tax: $36.00",
            "Total: $486.00",
        ],
    )
    created.append(p1)

    p2 = target_dir / "02_acme_cloud_inv1042_forwarded.pdf"
    write_text_pdf(
        p2,
        [
            "Vendor: Acme Cloud Services LLC",
            "Invoice Number: INV-1042",
            "Invoice Date: 2026-12-18",
            "Due Date: 2027-01-17",
            "Currency: USD",
            "Subtotal: $450.00",
            "Tax: $36.00",
            "Total: $486.00",
        ],
    )
    created.append(p2)

    p3 = target_dir / "03_harbor_supplies_mismatch.pdf"
    write_text_pdf(
        p3,
        [
            "Vendor: Harbor Office Supplies",
            "Invoice Number: HOS-887",
            "Invoice Date: 2026-12-19",
            "Currency: USD",
            "Subtotal: $100.00",
            "Tax: $8.00",
            "Total: $120.00",
        ],
    )
    created.append(p3)

    p4 = target_dir / "04_blurry_cafe_receipt.png"
    img = Image.new("RGB", (480, 320), color=(248, 246, 240))
    draw = ImageDraw.Draw(img)
    draw.text((28, 30), "CORNER CAFE RECEIPT\nDate: 2026-12-20\nCoffee & Lunch: $24.50\nTax: $2.00\nTotal: $26.50", fill=(30, 30, 30))
    img.save(p4)
    created.append(p4)

    return created
