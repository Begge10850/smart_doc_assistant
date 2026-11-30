"""Authenticated FastAPI intake for trusted clients."""

import base64
import binascii
from datetime import date
import hmac
from io import BytesIO
import os
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from customer_intake import (
    COMPLAINT_REQUIREMENTS,
    CONFIGURED_CARRIER,
    MAX_EVIDENCE_FILES,
    MAX_TOTAL_EVIDENCE_BYTES,
    SUPPORTED_EVIDENCE_TYPES,
    build_customer_complaint,
    validate_customer_submission,
)


app = FastAPI(title="Saidia Claims API")
MAX_ENCODED_FILE_BYTES = 4 * ((MAX_TOTAL_EVIDENCE_BYTES + 2) // 3)
MAX_REQUEST_BYTES = MAX_ENCODED_FILE_BYTES + 128 * 1024


class Attachment(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    content_base64: str = Field(min_length=1, max_length=MAX_ENCODED_FILE_BYTES)
    proof_of_value: bool = False


class ComplaintDetails(BaseModel):
    model_config = ConfigDict(extra="forbid")

    delivery_date: date | None = None
    expected_delivery_date: date | None = None
    carrier_recorded_delivery_date: date | None = None
    promised_delivery_date: date | None = None
    actual_delivery_date: date | None = None
    package_contents_description: str | None = Field(default=None, max_length=5000)
    missing_items_description: str | None = Field(default=None, max_length=5000)
    tracking_status: str | None = Field(default=None, max_length=500)
    service_type: str | None = Field(default=None, max_length=500)
    promised_duration_days: int | None = Field(default=None, ge=1)
    recipient_statement: bool | None = None


ComplaintType = Literal["parcel_damage", "lost_parcel", "late_delivery", "partial_loss", "non_delivery"]
DATE_FIELD_BY_COMPLAINT = {
    "parcel_damage": "delivery_date",
    "partial_loss": "delivery_date",
    "lost_parcel": "expected_delivery_date",
    "late_delivery": "actual_delivery_date",
    "non_delivery": "carrier_recorded_delivery_date",
}


class IntakeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claimant_role: Literal["sender", "recipient"]
    tracking_number: str = Field(min_length=1, max_length=200)
    country: Literal["Germany", "France"]
    complaint_type: ComplaintType
    customer_email: str = Field(min_length=1, max_length=254)
    declared_value: str | None = Field(default=None, max_length=40)
    additional_information: str = Field(default="", max_length=10000)
    complaint_details: ComplaintDetails
    evidence_types: list[str] = Field(default_factory=list, max_length=6)
    attachments: list[Attachment] = Field(default_factory=list, max_length=MAX_EVIDENCE_FILES)


def prepare_intake(payload):
    details = payload.complaint_details.model_dump(exclude_none=True)
    details["declared_value"] = payload.declared_value
    delivery_date = details.get(DATE_FIELD_BY_COMPLAINT[payload.complaint_type])
    supporting_files, receipts = [], []
    total_bytes = 0
    categories = set(payload.evidence_types)
    categories.discard("proof_of_value")
    allowed_categories = set(COMPLAINT_REQUIREMENTS[payload.complaint_type]["required_evidence"])
    if not categories <= allowed_categories:
        raise HTTPException(422, "Unsupported evidence category for this complaint.")

    for attachment in payload.attachments:
        extension = Path(attachment.name).suffix.lower().lstrip(".")
        if extension not in SUPPORTED_EVIDENCE_TYPES:
            raise HTTPException(422, "Unsupported attachment format.")
        if attachment.proof_of_value and (
            "proof_of_value" not in allowed_categories
            or extension not in {"pdf", "jpg", "jpeg", "png"}
        ):
            raise HTTPException(422, "Unsupported proof-of-value attachment.")
        try:
            data = base64.b64decode(attachment.content_base64, validate=True)
        except (ValueError, binascii.Error):
            raise HTTPException(422, "Invalid attachment encoding.") from None
        total_bytes += len(data)
        if total_bytes > MAX_TOTAL_EVIDENCE_BYTES:
            raise HTTPException(413, "Combined evidence exceeds 50 MB.")
        if not data:
            raise HTTPException(422, "An attachment is empty.")
        item = BytesIO(data)
        item.name = Path(attachment.name).name
        item.type = {
            "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
            "pdf": "application/pdf", "txt": "text/plain",
            "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        }[extension]
        (receipts if attachment.proof_of_value else supporting_files).append(item)

    if receipts:
        categories.add("proof_of_value")
    files = supporting_files + receipts
    errors = validate_customer_submission(
        payload.tracking_number, payload.country, delivery_date,
        payload.complaint_type, payload.customer_email, files,
        complaint_details=details, evidence_types=categories,
        photo_evidence_files=supporting_files,
    )
    if errors:
        raise HTTPException(422, errors)
    complaint = build_customer_complaint(
        payload.claimant_role, payload.tracking_number, payload.country,
        delivery_date, payload.declared_value, payload.complaint_type,
        payload.customer_email, payload.additional_information, files,
        complaint_details=details, evidence_types=categories,
    )
    for item in complaint["evidence"][len(supporting_files):]:
        item["evidence_category"] = "proof_of_value"
    return complaint


def submit_case(complaint, *, include_case=False):
    from customer_processing import process_customer_case_in_background
    from database import (
        DuplicateActiveShipmentError,
        create_customer_case,
        find_active_customer_case,
        record_duplicate_submission_attempt,
    )

    def reject_existing_case():
        existing = find_active_customer_case(complaint["tracking_number"], CONFIGURED_CARRIER)
        if existing:
            reference = existing["case_reference"]
            record_duplicate_submission_attempt(reference)
            raise HTTPException(409, {"code": "duplicate_case", "case_reference": reference})

    try:
        reject_existing_case()
        try:
            create_customer_case(complaint)
        except DuplicateActiveShipmentError:
            reject_existing_case()
            raise HTTPException(409, {"code": "duplicate_case"}) from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "Case storage is temporarily unavailable.") from None

    result = process_customer_case_in_background(complaint)
    jira = result.get("handoff_receipt", {}).get("jira_result", {})
    response = {
        "case_reference": complaint["case_reference"],
        "processing_status": result["downstream_processing_status"],
        "jira_issue_key": jira.get("issue_key"),
    }
    if include_case:
        receipt = result.get("handoff_receipt") or {}
        response["case"] = {
            key: complaint.get(key)
            for key in (
                "case_reference", "tracking_number", "customer_email", "complaint_type",
                "claimant_role", "carrier", "country", "reported_at", "delivery_date",
                "declared_value", "additional_information", "complaint_details",
                "evidence_types",
            )
        }
        response["case"].update({
            "downstream_processing_status": result["downstream_processing_status"],
            "analysis_status": result.get("analysis_status"),
            "case_analysis": result.get("case_analysis"),
            "handoff_receipt": {
                field: receipt[field]
                for field in ("event_id", "http_status", "jira_result")
                if field in receipt
            },
            "evidence": [
                {
                    field: item.get(field)
                    for field in ("file_name", "content_type", "processing_status",
                                  "document_id", "evidence_kind")
                }
                for item in result.get("evidence", [])
            ],
        })
    return response


@app.get("/healthz")
def health():
    return {"status": "ok"}


@app.post("/claims", status_code=201)
async def create_claim(request: Request, include_case: bool = False):
    token = os.getenv("SAIDIA_API_TOKEN")
    if not token:
        raise HTTPException(503, "Claim intake is unavailable.")
    supplied = request.headers.get("authorization", "").encode("utf-8")
    if not hmac.compare_digest(supplied, f"Bearer {token}".encode("utf-8")):
        raise HTTPException(401, "Valid bearer token required.")

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_REQUEST_BYTES:
            raise HTTPException(413, "Request is too large.")
        body.extend(chunk)
    try:
        payload = IntakeRequest.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "Invalid claim input.") from None
    return await run_in_threadpool(
        lambda: submit_case(prepare_intake(payload), include_case=include_case)
    )
