"""Shared processing for Saidia's Streamlit form and API."""

import hashlib
import json
import os
from pathlib import Path
import tempfile
import time

from agent_engine import DocumentAgentError, NonIncidentDocumentError, prepare_incident_case
from azure_receipt_ocr import scan_azure_receipt
from case_handoff import (
    CUSTOMER_HANDOFF_EVENT_TYPE,
    CUSTOMER_HANDOFF_EVENT_VERSION,
    customer_case_handoff_enabled,
    send_customer_case_to_make,
)
from customer_intake import IMAGE_EVIDENCE_TYPES, POLICY_EVIDENCE_BY_TYPE
from database import (
    get_customer_case_for_handoff,
    record_processing_event,
    save_customer_case_analysis,
    save_customer_workflow_result,
    save_document_chunks,
    search_document_chunks,
    update_customer_case_status,
    update_customer_evidence,
    upsert_document,
)
from embedding_config import EMBEDDING_MODEL
from rag_pipeline import process_document
from receipt_ocr import receipt_value_comparison
from evidence_storage import create_evidence_download_url, upload_customer_evidence
from s3_upload import scan_receipt
from vector_store import chunk_text, embed_chunks


def run_customer_stage(
    case_reference, stage, function, *args, evidence_id=None, function_kwargs=None
):
    """Run one case stage and persist latency without logging customer content."""
    started_at = time.perf_counter()
    try:
        result = function(*args, **(function_kwargs or {}))
    except Exception as exc:
        duration_ms = round((time.perf_counter() - started_at) * 1000, 2)
        try:
            record_processing_event(
                case_reference=case_reference,
                evidence_id=evidence_id,
                stage=stage,
                duration_ms=duration_ms,
                status="failed",
                error_category=type(exc).__name__,
            )
        except Exception:
            pass
        raise

    duration_ms = round((time.perf_counter() - started_at) * 1000, 2)
    record_processing_event(
        case_reference=case_reference,
        evidence_id=evidence_id,
        stage=stage,
        duration_ms=duration_ms,
        status="completed",
    )
    return result


def process_customer_evidence(complaint):
    """Store images for people and route text documents to the RAG index."""
    for item in complaint["evidence"]:
        file_data = item.pop("data")
        extension = Path(item["file_name"]).suffix.lower().lstrip(".")
        item["evidence_kind"] = "image" if extension in IMAGE_EVIDENCE_TYPES else "document"
        item["s3_object_key"] = run_customer_stage(
            complaint["case_reference"],
            "evidence_upload",
            upload_customer_evidence,
            file_data,
            item["file_name"],
            complaint["case_reference"],
            evidence_id=item["evidence_id"],
        )
        item["upload_status"] = "stored_private"

        if item.get("evidence_category") == "proof_of_value":
            result = {"status": "manual_review", "reason": "Receipt OCR is disabled."}
            if os.getenv("ENABLE_RECEIPT_OCR", "").strip().lower() == "true":
                try:
                    azure_ocr_endpoint = os.getenv("AZURE_RECEIPT_OCR_ENDPOINT")
                    scan = scan_azure_receipt if azure_ocr_endpoint else scan_receipt
                    result = run_customer_stage(
                        complaint["case_reference"], "receipt_ocr", scan,
                        file_data, item["file_name"], evidence_id=item["evidence_id"],
                        function_kwargs={"endpoint": azure_ocr_endpoint} if azure_ocr_endpoint else None,
                    )
                except Exception:
                    result = {
                        "status": "manual_review",
                        "reason": "Automatic extraction failed. Inspect the original.",
                    }
            if result["status"] == "extracted_pending_review":
                result["comparison"] = receipt_value_comparison(
                    result.get("total_amount") or result.get("total_text"), result.get("currency"),
                    complaint.get("declared_value"),
                )
            complaint.setdefault("receipt_extractions", []).append({
                "evidence_id": item["evidence_id"],
                "file_name": item["file_name"],
                **result,
            })
            item["processing_status"] = "ready_for_human_review"
            update_customer_evidence(item)
            continue

        if item["evidence_kind"] == "image":
            item["processing_status"] = "ready_for_human_review"
            update_customer_evidence(item)
            continue

        result = run_customer_stage(
            complaint["case_reference"],
            "document_extraction",
            process_uploaded_bytes,
            file_data,
            item["file_name"],
            evidence_id=item["evidence_id"],
        )
        extracted_text = result["text"]
        metadata = result["metadata"]
        chunks = run_customer_stage(
            complaint["case_reference"],
            "document_chunking",
            chunk_text,
            extracted_text,
            evidence_id=item["evidence_id"],
        )
        if not chunks:
            raise RuntimeError("The evidence document produced no searchable text.")
        document_hash = hashlib.sha256(file_data).hexdigest()
        document_id = run_customer_stage(
            complaint["case_reference"],
            "document_persistence",
            upsert_document,
            evidence_id=item["evidence_id"],
            function_kwargs={
                "document_hash": document_hash,
                "original_file_name": item["file_name"],
                "s3_object_key": item["s3_object_key"],
                "content_type": item["content_type"],
                "size_bytes": item["size_bytes"],
                "document_kind": metadata.get("document_kind"),
                "extraction_method": metadata.get("extraction_method"),
                "used_vision": metadata.get("used_vision", False),
                "page_count": metadata.get("page_count"),
                "extracted_word_count": metadata.get("extracted_word_count"),
                "extracted_character_count": metadata.get(
                    "extracted_character_count"
                ),
                "extracted_text": extracted_text,
                "processing_status": "processed",
            },
        )
        embeddings = run_customer_stage(
            complaint["case_reference"],
            "embedding",
            embed_chunks,
            chunks,
            evidence_id=item["evidence_id"],
        )
        run_customer_stage(
            complaint["case_reference"],
            "vector_persistence",
            save_document_chunks,
            evidence_id=item["evidence_id"],
            function_kwargs={
                "document_id": document_id,
                "chunks": chunks,
                "embeddings": embeddings,
                "embedding_model": EMBEDDING_MODEL,
            },
        )
        item.update({
            "document_id": document_id,
            "chunk_count": len(chunks),
            "extraction_metadata": metadata,
            "processing_status": "indexed",
        })
        update_customer_evidence(item)

    complaint["downstream_processing_status"] = "evidence_processed"
    update_customer_case_status(
        complaint["case_reference"], "evidence_processed"
    )
    return complaint


def retrieve_customer_evidence_context(complaint):
    """Retrieve focused document passages for grounded case preparation."""
    searchable_items = [
        item for item in complaint["evidence"] if item.get("document_id")
    ]
    if not searchable_items:
        return []
    queries = [
        "shipment tracking number carrier country delivery date",
        "invoice purchase price declared value proof of value",
        "description of parcel damage loss delay or non-delivery",
    ]
    query_embeddings = embed_chunks(queries)
    excerpts = []
    for item in searchable_items:
        document_id = item["document_id"]
        seen_chunks = set()
        for query, query_embedding in zip(queries, query_embeddings):
            rows = search_document_chunks(
                document_id=document_id,
                query_embedding=query_embedding,
                limit=2,
            )
            for chunk_index, chunk_text_value, similarity in rows:
                if chunk_index in seen_chunks:
                    continue
                seen_chunks.add(chunk_index)
                excerpts.append(
                    f"[Evidence: {item['file_name']}; chunk {chunk_index}; "
                    f"similarity {float(similarity):.3f}]\n{chunk_text_value}"
                )
    return excerpts


def prepare_customer_case_analysis(complaint):
    """Prepare a grounded case using structured intake and retrieved evidence."""
    evidence_labels = []
    for item in complaint["evidence"]:
        if item.get("evidence_category") == "proof_of_value":
            evidence_labels.append(
                f"Customer-labelled proof of value: {item['file_name']} "
                "(stored for human review)"
            )
        elif item.get("evidence_kind") == "image":
            evidence_labels.append(
                f"Customer-uploaded photograph: {item['file_name']} "
                "(stored for human review; not automatically interpreted)"
            )
        else:
            evidence_labels.append(f"Searchable document: {item['file_name']}")

    retrieved_excerpts = retrieve_customer_evidence_context(complaint)
    complaint_type = complaint["complaint_type"]
    date_label = complaint_delivery_date_label(complaint_type)
    source_text = "\n".join([
        "Customer logistics complaint",
        f"Incident ID: {complaint['case_reference']}",
        f"Tracking number: {complaint['tracking_number']}",
        f"Carrier: {complaint['carrier']}",
        f"Country: {complaint['country']}",
        f"{date_label}: {complaint['delivery_date'] or 'Not applicable or unknown'}",
        f"Declared value: {complaint['declared_value'] or 'Not supplied'}",
        f"Incident type: {complaint['complaint_type']}",
        f"Reported date: {complaint['reported_at'][:10]}",
        f"Claimant role: {complaint['claimant_role']}",
        f"Customer statement: {complaint['additional_information'] or 'Not supplied'}",
        "Complaint-specific facts: "
        + json.dumps(complaint.get("complaint_details", {}), sort_keys=True),
        "Evidence supplied: "
        + "; ".join(
            POLICY_EVIDENCE_BY_TYPE.get(item, item)
            for item in complaint.get("evidence_types", [])
        ),
        "Evidence available:",
        *(f"- {label}" for label in evidence_labels),
        "Retrieved evidence passages:",
        *(retrieved_excerpts or ["- No searchable document passages were available."]),
    ])
    analysis = prepare_incident_case(
        source_text,
        source_file=f"{complaint['case_reference']}-customer-submission",
        source_document_hash=hashlib.sha256(
            complaint["case_reference"].encode("utf-8")
        ).hexdigest(),
        customer_complaint=complaint,
    )
    return {
        **analysis.to_dict(),
        "receipt_extractions": complaint.get("receipt_extractions", []),
    }


def complete_customer_case_processing(complaint):
    """Prepare persisted evidence, analysis, and optional operational handoff."""
    processing_started = time.perf_counter()
    complaint = process_customer_evidence(complaint)

    try:
        analysis = run_customer_stage(
            complaint["case_reference"],
            "grounded_case_analysis",
            prepare_customer_case_analysis,
            complaint,
        )
        complaint["case_analysis"] = analysis
        complaint["analysis_status"] = "completed"
        save_customer_case_analysis(
            complaint["case_reference"], analysis, "completed"
        )
    except (DocumentAgentError, NonIncidentDocumentError):
        complaint["analysis_status"] = "needs_human_preparation"
        receipt_results = complaint.get("receipt_extractions", [])
        complaint["case_analysis"] = (
            {"receipt_extractions": receipt_results} if receipt_results else None
        )
        save_customer_case_analysis(
            complaint["case_reference"],
            complaint["case_analysis"],
            "needs_human_preparation",
        )

    if customer_case_handoff_enabled():
        handoff_event_id = f"customer-handoff-{complaint['case_reference']}"
        try:
            persisted_case = get_customer_case_for_handoff(
                complaint["case_reference"]
            )
            handoff_receipt = run_customer_stage(
                complaint["case_reference"],
                "make_handoff",
                send_customer_case_to_make,
                persisted_case,
                function_kwargs={
                    "download_url_factory": create_evidence_download_url,
                },
            )
        except Exception:
            # The report remains safely received when an internal handoff fails.
            try:
                save_customer_workflow_result(
                    case_reference=complaint["case_reference"],
                    event_id=handoff_event_id,
                    event_type=CUSTOMER_HANDOFF_EVENT_TYPE,
                    event_version=CUSTOMER_HANDOFF_EVENT_VERSION,
                    handoff_status="failed",
                    error_message="The Make handoff did not complete.",
                )
            except Exception:
                pass
            complaint["downstream_processing_status"] = "handoff_failed"
            update_customer_case_status(
                complaint["case_reference"],
                "handoff_failed",
                "The Make handoff did not complete.",
            )
        else:
            complaint["handoff_receipt"] = handoff_receipt
            complaint["downstream_processing_status"] = "handoff_accepted"
            update_customer_case_status(
                complaint["case_reference"], "handoff_accepted"
            )
            try:
                save_customer_workflow_result(
                    case_reference=complaint["case_reference"],
                    event_id=handoff_receipt["event_id"],
                    event_type=CUSTOMER_HANDOFF_EVENT_TYPE,
                    event_version=CUSTOMER_HANDOFF_EVENT_VERSION,
                    handoff_status=handoff_receipt["status"],
                    jira_result=handoff_receipt.get("jira_result"),
                )
            except Exception:
                # A successful external handoff remains successful even if its
                # local receipt needs an operational persistence retry.
                pass
    else:
        complaint["downstream_processing_status"] = "ready_for_handoff"
        update_customer_case_status(
            complaint["case_reference"], "ready_for_handoff"
        )

    record_processing_event(
        case_reference=complaint["case_reference"],
        stage="submission_to_ready",
        duration_ms=round(
            (time.perf_counter() - processing_started) * 1000,
            2,
        ),
        status="completed",
    )
    return complaint


def process_customer_case_in_background(complaint):
    """Finish evidence, analysis, and handoff after the case is acknowledged."""
    try:
        return complete_customer_case_processing(complaint)
    except Exception as exc:
        for evidence_item in complaint["evidence"]:
            evidence_item.pop("data", None)
        complaint["downstream_processing_status"] = "evidence_processing_failed"
        complaint["processing_error"] = str(exc)
        try:
            update_customer_case_status(
                complaint["case_reference"],
                "evidence_processing_failed",
                "Evidence processing did not complete.",
            )
        except Exception:
            pass
        return complaint


def process_uploaded_bytes(file_data, file_name):
    """Process the original upload bytes without downloading the stored copy."""
    with tempfile.TemporaryDirectory(prefix="saidia-processing-") as temp_dir:
        local_path = Path(temp_dir) / Path(file_name).name
        local_path.write_bytes(file_data)
        return process_document(str(local_path))


def complaint_delivery_date_label(complaint_type):
    return {
        "lost_parcel": "Expected delivery date",
        "non_delivery": "Date marked delivered by the carrier",
        "parcel_damage": "Actual delivery date",
        "partial_loss": "Actual delivery date",
        "late_delivery": "Actual delivery date",
    }.get(complaint_type, "Delivery date")
