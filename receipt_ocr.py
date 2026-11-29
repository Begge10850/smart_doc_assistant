"""Extract receipt totals without deciding whether a claim is valid."""

from decimal import Decimal, InvalidOperation
from pathlib import Path
import re


TEXTRACT_REGION = "eu-central-1"
MAX_IMAGE_BYTES = 5 * 1024 * 1024


def read_receipt_total(file_data, file_name, *, analyze_expense):
    """Return a reviewable amount or explain why human inspection is needed."""
    extension = Path(file_name).suffix.lower()
    if extension == ".pdf":
        import pymupdf

        try:
            with pymupdf.open(stream=file_data, filetype="pdf") as document:
                if len(document) != 1 or document.needs_pass:
                    return {"status": "manual_review", "reason": "Provide a readable single-page receipt for automatic extraction."}
                page = document[0]
                scale = min(2, 2400 / max(page.rect.width, page.rect.height))
                file_data = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale)).tobytes("png")
        except (ValueError, RuntimeError):
            return {"status": "manual_review", "reason": "The PDF could not be rendered."}
    elif extension not in {".png", ".jpg", ".jpeg"}:
        return {"status": "manual_review", "reason": "Automatic extraction supports JPEG, PNG and single-page PDF."}

    if not file_data or len(file_data) > MAX_IMAGE_BYTES:
        return {"status": "manual_review", "reason": "The image is empty or exceeds the OCR size limit."}

    documents = analyze_expense(Document={"Bytes": file_data}).get("ExpenseDocuments", [])
    totals = [
        field for document in documents for field in document.get("SummaryFields", [])
        if field.get("Type", {}).get("Text") == "TOTAL"
    ]
    if len(documents) != 1 or len(totals) != 1:
        return {"status": "manual_review", "reason": "A single receipt total could not be identified."}
    total = totals[0]
    value = total.get("ValueDetection", {})
    return {
        "status": "extracted_pending_review" if value.get("Text") else "manual_review",
        "total_text": value.get("Text"),
        "currency": total.get("Currency", {}).get("Code"),
        "confidence": value.get("Confidence"),
    }


def receipt_value_comparison(total_text, currency, declared_value):
    """Compare unambiguous EUR values. Preserve the provider's original text."""
    if currency != "EUR" or not total_text:
        return "manual_review"
    numeric = total_text.replace("EUR", "").replace("€", "").strip()
    if not re.fullmatch(r"\d+(?:[.,]\d{2})?", numeric):
        return "manual_review"
    try:
        amount = Decimal(numeric.replace(",", "."))
        declared = Decimal(str(declared_value))
    except InvalidOperation:
        return "manual_review"
    if not declared.is_finite():
        return "manual_review"
    return "match" if amount == declared else "different"
