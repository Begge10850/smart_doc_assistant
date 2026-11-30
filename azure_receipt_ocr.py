"""Extract receipt totals with Azure Document Intelligence."""

from decimal import Decimal
from functools import lru_cache
from io import BytesIO
import os
from pathlib import Path
import re


MAX_DOCUMENT_BYTES = 4_000_000
CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".pdf": "application/pdf",
}


@lru_cache(maxsize=1)
def _receipt_client(endpoint):
    from azure.ai.documentintelligence import DocumentIntelligenceClient
    from azure.identity import ManagedIdentityCredential

    credential = ManagedIdentityCredential(client_id=os.getenv("AZURE_CLIENT_ID"))
    return DocumentIntelligenceClient(
        endpoint=endpoint,
        credential=credential,
        connection_timeout=5,
        read_timeout=12,
        retry_total=0,
        polling_interval=2,
    )


def scan_azure_receipt(file_data, file_name, endpoint):
    extension = Path(file_name).suffix.lower()
    if extension not in CONTENT_TYPES:
        return {"status": "manual_review", "reason": "Automatic extraction supports JPEG, PNG and single-page PDF."}
    if not file_data or len(file_data) > MAX_DOCUMENT_BYTES:
        return {"status": "manual_review", "reason": "The receipt is empty or exceeds the 4 MB Azure OCR limit."}
    if extension == ".pdf":
        import pymupdf

        try:
            with pymupdf.open(stream=file_data, filetype="pdf") as document:
                if len(document) != 1 or document.needs_pass:
                    return {"status": "manual_review", "reason": "Provide a readable single-page receipt for automatic extraction."}
        except (ValueError, RuntimeError):
            return {"status": "manual_review", "reason": "The PDF could not be opened."}

    operation = _receipt_client(endpoint).begin_analyze_document(
        "prebuilt-receipt", BytesIO(file_data), content_type=CONTENT_TYPES[extension],
    )
    result = operation.result(timeout=25)
    documents = result.documents or []
    total = (documents[0].fields or {}).get("Total") if len(documents) == 1 else None
    if total is None:
        return {"status": "manual_review", "reason": "A single receipt total could not be identified."}

    amount = total.value_number
    currency = None
    if total.value_currency is not None:
        amount = total.value_currency.amount
        currency = total.value_currency.currency_code
    if amount is None:
        return {"status": "manual_review", "reason": "The receipt total could not be read as a number."}
    decimal_amount = Decimal(str(amount))
    if not decimal_amount.is_finite():
        return {"status": "manual_review", "reason": "The receipt total could not be read as a number."}
    total_amount = format(decimal_amount, "f")
    total_text = (total.content or "").strip() or total_amount
    if decimal_amount.as_tuple().exponent >= -2:
        total_amount = format(decimal_amount, ".2f")
    # Some receipts return a numeric Total and put the currency only in its text.
    explicit_currencies = {
        code for code, pattern in {
            "EUR": r"€|(?<![A-Za-z])EUR(?![A-Za-z])",
            "USD": r"US\$|(?<![A-Za-z])USD(?![A-Za-z])",
        }.items() if re.search(pattern, total_text, re.IGNORECASE)
    }
    if currency:
        explicit_currencies.add(currency.upper())
    currency = next(iter(explicit_currencies)) if len(explicit_currencies) == 1 else None
    return {
        "status": "extracted_pending_review",
        "total_text": total_text,
        "total_amount": total_amount,
        "currency": currency,
        "confidence": total.confidence * 100 if total.confidence is not None else None,
    }
