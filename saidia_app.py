import asyncio
import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import time
from zoneinfo import ZoneInfo

import streamlit as st

from agent_engine import (
    answer_customer_case_question,
    DocumentAgentError,
    NonIncidentDocumentError,
    prepare_incident_case,
    run_document_agent,
)
from case_handoff import (
    CaseHandoffError,
    send_case_to_make,
)
from claim_api_client import ClaimApiDuplicate, send_claim
from customer_intake import (
    COMPLAINT_TYPE_LABELS,
    COMPLAINT_REQUIREMENTS,
    CONFIGURED_CARRIER,
    DUPLICATE_CASE_MESSAGE,
    EVIDENCE_TYPE_LABELS,
    SUPPORTED_COUNTRIES,
    SUPPORTED_EVIDENCE_TYPES,
    build_customer_complaint,
    validate_customer_submission,
)
from customer_processing import (
    complaint_delivery_date_label,
    complete_customer_case_processing,
    process_customer_case_in_background,
    process_uploaded_bytes,
)
from s3_upload import (
    S3UploadError,
    upload_to_s3,
)
from embedding_config import EMBEDDING_MODEL
from vector_store import chunk_text, embed_chunks
from database import (
    DuplicateActiveShipmentError,
    create_customer_case,
    document_has_embeddings,
    find_active_customer_case,
    record_duplicate_submission_attempt,
    record_processing_event,
    save_document_chunks,
    update_customer_case_status,
    upsert_document,
)


# Fix asyncio initialization for environments that do not provide a loop.
try:
    asyncio.get_running_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())


DOCUMENT_STATE_KEYS = [
    "processing_requested",
    "uploaded_file_name",
    "uploaded_file_data",
    "processed_doc_hash",
    "processed_file_name",
    "s3_object_key",
    "document_id",
    "extracted_text",
    "document_metadata",
    "chunks",
    "chat_messages",
    "incident_case",
    "case_handoff_receipt",
    "incident_workflow_error",
    "non_incident_message",
    "processing_timings",
]

CUSTOMER_FORM_WIDGET_KEYS = [
    "customer_claimant_role",
    "customer_tracking_number",
    "customer_country",
    "customer_incident_type",
    "customer_email",
    "customer_delivery_date",
    "customer_expected_delivery_date",
    "customer_carrier_recorded_delivery_date",
    "customer_service_type",
    "customer_promised_duration_days",
    "customer_promised_delivery_date",
    "customer_actual_delivery_date",
    "customer_tracking_status",
    "customer_package_contents_description",
    "customer_missing_items_description",
    "customer_recipient_statement",
    "customer_evidence_types",
    "customer_declared_value",
    "customer_evidence_files",
    "customer_proof_of_value_files",
    "customer_additional_information",
]


def reset_customer_form_state():
    """Clear every customer widget, including the evidence uploader."""
    for key in CUSTOMER_FORM_WIDGET_KEYS:
        st.session_state.pop(key, None)


@st.cache_resource
def get_customer_processing_executor():
    """Keep customer follow-up work off the response-rendering thread."""
    return ThreadPoolExecutor(max_workers=2)


def start_customer_report():
    """Open a fresh complaint form."""
    reset_customer_form_state()
    st.session_state.pop("customer_complaint", None)
    st.session_state.pop("customer_case_handoff_receipt", None)
    st.session_state.pop("customer_case_chat_messages", None)
    st.session_state.pop("customer_processing_future", None)
    st.session_state.pop("duplicate_case_reference", None)
    st.session_state.customer_intake_view = "form"


def return_to_case_options():
    """Abandon an unfinished form and return to the customer landing view."""
    reset_customer_form_state()
    st.session_state.pop("customer_complaint", None)
    st.session_state.pop("customer_case_chat_messages", None)
    st.session_state.pop("customer_processing_future", None)
    st.session_state.pop("duplicate_case_reference", None)
    st.session_state.customer_intake_view = "landing"



def clear_document_session():
    """Forget the processed document and its conversation."""
    for key in DOCUMENT_STATE_KEYS:
        st.session_state.pop(key, None)


def render_agent_trace(tool_trace):
    """Show which read-only tools the document agent selected."""
    if not tool_trace:
        return

    with st.expander("🧰 Agent activity", expanded=False):
        for step_number, step in enumerate(tool_trace, start=1):
            st.markdown(
                f"**{step_number}. `{step['tool']}`** — {step['summary']}"
            )




def timed_call(function, *args):
    """Return a function result together with its elapsed wall-clock seconds."""
    started_at = time.perf_counter()
    result = function(*args)
    return result, time.perf_counter() - started_at


def _display_value(value):
    if value is None or value == "":
        return "Not provided"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value) or "None"
    if isinstance(value, dict):
        return "; ".join(
            f"{key.replace('_', ' ').title()}: {_display_value(item)}"
            for key, item in value.items()
        ) or "None"
    return str(value)


def _display_datetime(value):
    """Format stored ISO timestamps for the NorthStar operations timezone."""
    if not value:
        return "Not provided"
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=ZoneInfo("UTC"))
        local = parsed.astimezone(ZoneInfo("Europe/Berlin"))
        return local.strftime("%-d %b %Y, %H:%M %Z")
    except (TypeError, ValueError):
        return _display_value(value)


def _render_detail_table(values, fields, *, formatters=None):
    formatters = formatters or {}
    rows = [
        {
            "Field": label,
            "Value": formatters.get(field, _display_value)(values.get(field)),
        }
        for field, label in fields
        if field in values
    ]
    if rows:
        st.table(rows)


def build_policy_assessment(analysis, case_details):
    """Turn deterministic policy results into a concise employee briefing."""
    if analysis.get("policy_match_status") != "matched":
        return {
            "classification": (
                "No single structured policy matched this case. It requires "
                "manual policy selection before any claim decision."
            ),
            "supporting_evidence": [],
            "filing": "Not assessed",
            "evidence": "Not assessed",
            "missing": ["A single applicable policy could not be established."],
        }

    policy_title = analysis.get("policy_title") or "The matched policy"
    policy_id = analysis.get("policy_id")
    incident_type = str(case_details.get("complaint_type") or "delivery issue").replace(
        "_", " "
    )
    country = case_details.get("country") or "the reported destination"
    classification = (
        f"The applicable internal policy is {policy_title}"
        + (f" ({policy_id})" if policy_id else "")
        + f". It is the NorthStar rule set for {incident_type} claims in {country}."
    )
    effective_date = analysis.get("policy_effective_date")
    reporting_window = analysis.get("reporting_window_days")
    deadline_basis = analysis.get("deadline_basis")
    if effective_date:
        classification += f" This policy version is effective from {effective_date}."
    if reporting_window is not None and deadline_basis:
        classification += (
            f" Its filing rule allows {reporting_window} days, measured as "
            f"{deadline_basis}."
        )

    required = list(analysis.get("required_evidence") or [])
    missing = list(analysis.get("missing_required_evidence") or [])
    normalized_missing = {str(item).strip().casefold() for item in missing}
    supporting_evidence = [
        item for item in required
        if str(item).strip().casefold() not in normalized_missing
    ]

    deadline = analysis.get("claim_deadline")
    reported_on_time = analysis.get("reported_on_time")
    if isinstance(reported_on_time, str):
        normalized = reported_on_time.strip().lower()
        reported_on_time = (
            True if normalized == "true" else False if normalized == "false" else None
        )
    days_late = None
    try:
        reported_date = datetime.fromisoformat(
            str(case_details.get("reported_at", ""))[:10]
        ).date()
        deadline_date = datetime.fromisoformat(str(deadline)).date()
        days_late = max((reported_date - deadline_date).days, 0)
    except (TypeError, ValueError):
        pass
    if deadline and reported_on_time is True:
        filing = f"Met — filed by the {deadline} deadline"
    elif deadline and reported_on_time is False:
        filing = (
            f"Missed — filed {days_late} day(s) after the {deadline} deadline"
            if days_late is not None
            else f"Missed — filed after the {deadline} deadline"
        )
    elif deadline:
        filing = f"Unresolved — deadline calculated as {deadline}"
    else:
        filing = "Unresolved — deadline could not be calculated"
    evidence_status = (
        f"Incomplete — {len(missing)} required item(s) missing"
        if missing else "Complete — all listed requirements are represented"
    )

    return {
        "classification": classification,
        "supporting_evidence": supporting_evidence,
        "filing": filing,
        "evidence": evidence_status,
        "missing": missing,
    }


def _render_bullets(items, *, empty_message):
    if items:
        st.markdown("\n".join(f"- {item}" for item in items))
    else:
        st.caption(empty_message)




def render_jira_ticket(
    jira_result, *, fallback_action=None, case_details=None,
    saidia_analysis=None, human_review=None, evidence=None
):
    """Present the allow-listed Jira result returned synchronously by Make."""
    st.markdown("**Jira ticket returned by the backend**")
    st.table([
        {"Field": label, "Value": jira_result.get(field, "Not returned")}
        for field, label in (
            ("issue_key", "Issue key"),
            ("issue_id", "Issue ID"),
            ("title", "Title"),
            ("routing", "Routing"),
            ("status", "Status"),
        )
    ])
    if case_details:
        st.markdown("#### Case details")
        details = case_details.get("complaint_details") or {}
        if isinstance(details, dict):
            case_details = {**case_details, **{
                key: details[key] for key in (
                    "package_contents_description", "carrier_recorded_delivery_date"
                ) if details.get(key)
            }}
        date_label = complaint_delivery_date_label(case_details.get("complaint_type"))
        tracking_date_fields = ()
        if case_details.get("complaint_type") == "lost_parcel":
            tracking_date_fields = ((
                "carrier_recorded_delivery_date", "Date marked delivered by the carrier"
            ),)
        _render_detail_table(case_details, (
            ("case_reference", "Case reference"),
            ("tracking_number", "Tracking number"),
            ("customer_email", "Customer email"),
            ("complaint_type", "Complaint type"),
            ("claimant_role", "Claimant role"),
            ("carrier", "Carrier"),
            ("country", "Country"),
            ("reported_at", "Reported at"),
            ("delivery_date", date_label),
            ("package_contents_description", "Parcel contents reported by the claimant"),
            *tracking_date_fields,
            ("declared_value", "Declared value"),
            ("additional_information", "Additional information"),
            ("complaint_details", "Complaint-specific details"),
            ("evidence_types", "Evidence types"),
        ), formatters={"reported_at": _display_datetime})

    if saidia_analysis:
        st.markdown("#### Saidia grounded analysis")
        receipt_results = saidia_analysis.get("receipt_extractions") or []
        if receipt_results:
            st.markdown("**Proof of value · pending human review**")
            st.table([
                {
                    "File": receipt["file_name"],
                    "Declared value": (case_details or {}).get("declared_value"),
                    "Extracted total": receipt.get("total_text"),
                    "Currency": receipt.get("currency"),
                    "Review note": receipt.get("reason") or {
                        "match": "Amounts match. Verify the receipt and relevant items.",
                        "different": "Amounts differ. Verify the receipt and relevant items.",
                    }.get(receipt.get("comparison"), "Verify the amount and currency manually."),
                }
                for receipt in receipt_results
            ])
        if saidia_analysis.get("factual_summary"):
            st.markdown("**Factual summary**")
            st.write(saidia_analysis["factual_summary"])

        assessment = build_policy_assessment(saidia_analysis, case_details or {})
        if saidia_analysis.get("policy_match_status") == "matched":
            st.success("Policy match established")
        else:
            st.warning("A single policy match was not established")

        st.markdown("**Applicable NorthStar policy—and why**")
        st.write(assessment["classification"])

        st.markdown("**Claim assessment**")
        st.table([
            {"Check": "Filing deadline", "Result": assessment["filing"]},
            {"Check": "Required evidence", "Result": assessment["evidence"]},
        ])
        if assessment["supporting_evidence"]:
            st.markdown("**Policy requirements represented in the submission**")
            st.caption("The reviewer still verifies any supporting files.")
            _render_bullets(assessment["supporting_evidence"], empty_message="")
        if assessment["missing"]:
            st.markdown("**Still needed or unresolved**")
            _render_bullets(assessment["missing"], empty_message="")

        recommended_action = (
            saidia_analysis.get("recommended_next_action") or fallback_action
        )
        if recommended_action:
            st.markdown("**Recommendation for the reviewing employee**")
            st.info(recommended_action)
        if saidia_analysis.get("analysis_status"):
            st.caption(
                "Analysis status: " + _display_value(saidia_analysis["analysis_status"])
            )

    if human_review:
        st.caption("Decision authority: a human reviewer makes the final claim decision.")

    evidence_rows = [
        {
            "File": item.get("file_name") or item.get("original_file_name"),
            "Type": item.get("content_type") or "Unknown",
            "Status": item.get("processing_status") or "Prepared",
        }
        for item in (evidence or [])
    ]
    if evidence_rows:
        st.markdown(f"#### Attachments ({len(evidence_rows)})")
        st.table(evidence_rows)


@st.fragment(run_every=2)
def render_customer_processing_wait():
    """Refresh only the waiting panel until background processing completes."""
    processing_future = st.session_state.get("customer_processing_future")
    if processing_future is None:
        st.rerun()
    if processing_future.done():
        try:
            submitted_complaint = processing_future.result()
        except Exception:
            submitted_complaint = st.session_state.get("customer_complaint", {})
            submitted_complaint["downstream_processing_status"] = (
                "evidence_processing_failed"
            )
        st.session_state.customer_complaint = submitted_complaint
        st.session_state.pop("customer_processing_future", None)
        st.rerun()

    with st.status("Preparing your case for human review…", expanded=True):
        st.progress(65, text="Processing case and creating the Jira review ticket")
        st.write("✓ Report received and case reference created")
        st.write("✓ Form hidden to prevent an accidental duplicate submission")
        st.write("⏳ Preparing evidence, applying policy, and waiting for Jira")
    st.caption(
        "You can keep this page open. Only this status panel refreshes while "
        "the form stays hidden."
    )


@st.fragment(run_every=1)
def render_claim_submission_wait():
    """Wait for the Azure claim without keeping the form on screen."""
    submission = st.session_state.customer_claim_submission
    if "future" not in submission:
        executor = get_customer_processing_executor()
        submission["future"] = executor.submit(send_claim, *submission.pop("arguments"))
    future = submission["future"]
    if not future.done():
        st.status("Submitting your report…", state="running")
        st.caption("Keep this page open while Saidia prepares your case and waits for Jira.")
        return

    try:
        complaint = future.result()
    except ClaimApiDuplicate as exc:
        st.session_state.duplicate_case_reference = exc.case_reference
        st.session_state.customer_intake_view = "duplicate"
    except Exception:
        st.session_state.customer_intake_view = "submission_unconfirmed"
    else:
        st.session_state.customer_complaint = complaint
        st.session_state.customer_intake_view = "success"
    st.session_state.reset_customer_form_on_rerun = True
    st.session_state.pop("customer_claim_submission")
    st.rerun()


def render_incident_case(incident_case):
    """Lead with the workflow result and keep detailed analysis available."""

    handoff_receipt = st.session_state.get("case_handoff_receipt")
    if handoff_receipt and handoff_receipt.get("case_id") == incident_case.case_id:
        st.success("The incident was routed to the operational workflow.")
        jira_result = handoff_receipt.get("jira_result", {})
        if jira_result:
            render_jira_ticket(
                jira_result,
                fallback_action=incident_case.recommended_next_action,
            )
        else:
            st.info(
                "The case was handed off successfully, but Make did not return "
                "ticket details."
            )
        st.caption(
            f"Event ID: `{handoff_receipt['event_id']}` · "
            f"HTTP {handoff_receipt['http_status']}"
        )
    else:
        st.warning(
            "The document was analyzed, but the Make handoff did not complete."
        )
        if st.session_state.get("incident_workflow_error"):
            st.caption(st.session_state.incident_workflow_error)
        if st.button(
            "Retry Make Handoff",
            key=f"retry_handoff_{incident_case.case_id}",
            use_container_width=True,
        ):
            with st.spinner("Retrying the operational handoff..."):
                try:
                    st.session_state.case_handoff_receipt = send_case_to_make(
                        incident_case
                    )
                    st.session_state.incident_workflow_error = None
                    st.rerun()
                except CaseHandoffError as exc:
                    st.session_state.incident_workflow_error = str(exc)
                    st.error(f"The case was not handed off: {exc}")

    with st.expander("View case analysis", expanded=False):
        fact_rows = [
            {"Field": "Case ID", "Value": incident_case.case_id},
            {"Field": "Incident ID", "Value": incident_case.incident_id or "Unresolved"},
            {"Field": "Tracking number", "Value": incident_case.tracking_number or "Unresolved"},
            {"Field": "Carrier", "Value": incident_case.carrier or "Unresolved"},
            {"Field": "Country", "Value": incident_case.country or "Unresolved"},
            {"Field": "Incident type", "Value": incident_case.incident_type or "Unresolved"},
            {"Field": "Delivery date", "Value": incident_case.delivery_date or "Unresolved"},
            {"Field": "Reported date", "Value": incident_case.reported_date or "Unresolved"},
            {"Field": "Declared value", "Value": incident_case.declared_value or "Unresolved"},
        ]
        st.table(fact_rows)
        st.markdown(f"**Factual summary:** {incident_case.factual_summary}")

        if incident_case.policy_match_status == "matched":
            st.markdown(
                f"**Matched evaluation policy:** {incident_case.policy_title} "
                f"(`{incident_case.policy_id}`)"
            )
            if incident_case.policy_is_fictional:
                st.caption(
                    "This is a fictional project evaluation policy, not verified "
                    "real-world carrier terms."
                )
        else:
            st.warning(
                "No single matching evaluation policy was found. The case must not "
                "be treated as policy-compliant."
            )

        timing_value = (
            "Yes"
            if incident_case.reported_on_time is True
            else "No"
            if incident_case.reported_on_time is False
            else "Not determined"
        )
        st.markdown(
            f"**Claim deadline:** {incident_case.claim_deadline or 'Not determined'}  \n"
            f"**Reported on time:** {timing_value}"
        )

        st.markdown("**Evidence explicitly listed as supplied:**")
        if incident_case.evidence_supplied:
            for item in incident_case.evidence_supplied:
                st.markdown(f"- {item}")
        else:
            st.markdown("- None identified")

        st.markdown("**Missing required policy evidence:**")
        if incident_case.missing_required_evidence:
            for item in incident_case.missing_required_evidence:
                st.markdown(f"- {item}")
        else:
            st.markdown("- None identified from the matched evaluation policy")

        if incident_case.unresolved_fields:
            st.markdown(
                "**Unresolved document fields:** "
                + ", ".join(incident_case.unresolved_fields)
            )
        st.markdown(
            f"**Recommended next action:** {incident_case.recommended_next_action}"
        )
        case_json = json.dumps(incident_case.to_dict(), indent=2)
        st.download_button(
            "Download structured case JSON",
            data=case_json,
            file_name=f"{incident_case.case_id}.json",
            mime="application/json",
            key=f"download_{incident_case.case_id}",
        )


st.set_page_config(page_title="Saidia Claims Assistant", layout="wide")
st.title("Saidia")
st.markdown(
    "Report a delivery problem and provide the information needed for your "
    "case to be reviewed."
)

if st.session_state.pop("reset_customer_form_on_rerun", False):
    reset_customer_form_state()

customer_intake_view = st.session_state.setdefault(
    "customer_intake_view", "landing"
)
if st.session_state.get("customer_claim_submission") is not None:
    customer_intake_view = "submitting"

if customer_intake_view == "landing":
    st.subheader("How can we help?")
    st.markdown("Report a new delivery problem for human review.")
    st.button(
        "Report a new problem",
        type="primary",
        use_container_width=True,
        on_click=start_customer_report,
    )

elif customer_intake_view == "form":
    st.button(
        "← Back to case options",
        key="back_from_customer_report",
        on_click=return_to_case_options,
    )
    st.subheader("Report a Delivery Problem")
    st.caption(
        f"Fictional evaluation environment for {CONFIGURED_CARRIER}. "
        "Policies are project examples, not real carrier terms."
    )

    incident_type = st.selectbox(
        "What happened?",
        options=list(COMPLAINT_TYPE_LABELS),
        index=None,
        placeholder="Select a problem",
        format_func=lambda value: COMPLAINT_TYPE_LABELS[value],
        key="customer_incident_type",
        help=(
            "Package is lost means tracking has no valid delivery event. "
            "Delivered but not received means carrier tracking explicitly shows delivered."
        ),
    )
    if incident_type:
        requirements = COMPLAINT_REQUIREMENTS[incident_type]
        st.info(
            "Required evidence: "
            + "; ".join(
                EVIDENCE_TYPE_LABELS[item]
                for item in requirements["required_evidence"]
            )
        )

    complaint_details = {}
    evidence_types = []
    proof_of_value_files = []
    delivery_date = None
    with st.form("customer_complaint_form", clear_on_submit=False):
        claimant_role = st.radio(
            "Are you the sender or recipient?",
            options=["Recipient", "Sender"],
            horizontal=True,
            key="customer_claimant_role",
        )
        tracking_number = st.text_input(
            "Tracking number",
            placeholder="Enter your parcel tracking number",
            key="customer_tracking_number",
        )
        country = st.selectbox(
            "Destination country",
            options=SUPPORTED_COUNTRIES,
            index=None,
            placeholder="Select a country",
            key="customer_country",
        )
        customer_email = st.text_input(
            "Contact email",
            placeholder="Enter an email address the case team can use to contact you",
            key="customer_email",
        )
        declared_value = ""
        if incident_type in {"parcel_damage", "partial_loss"}:
            delivery_date = st.date_input(
                "Actual delivery date *", value=None, key="customer_delivery_date"
            )
            complaint_details["delivery_date"] = delivery_date
        elif incident_type == "lost_parcel":
            expected_date = st.date_input(
                "Expected delivery date *", value=None,
                key="customer_expected_delivery_date",
            )
            delivery_date = expected_date
            complaint_details["expected_delivery_date"] = expected_date
            complaint_details["tracking_status"] = st.text_input(
                "Latest carrier tracking status *",
                placeholder="For example, departed regional hub on 12 August",
                key="customer_tracking_status",
            )
            complaint_details["carrier_recorded_delivery_date"] = st.date_input(
                "Date marked delivered by the carrier (if applicable)", value=None,
                key="customer_carrier_recorded_delivery_date",
                help="If tracking shows delivered and you did not receive the parcel, select that complaint type for the applicable policy.",
            )
            complaint_details["package_contents_description"] = st.text_area(
                "Parcel contents *", key="customer_package_contents_description"
            )
        elif incident_type == "late_delivery":
            complaint_details["service_type"] = st.text_input(
                "Delivery service type *",
                placeholder="For example, NorthStar Express",
                key="customer_service_type",
            )
            complaint_details["promised_duration_days"] = st.number_input(
                "Promised transit duration in days (if known)",
                min_value=1, value=None, step=1,
                key="customer_promised_duration_days",
            )
            complaint_details["promised_delivery_date"] = st.date_input(
                "Promised delivery date *", value=None,
                key="customer_promised_delivery_date",
            )
            actual_date = st.date_input(
                "Actual delivery date *", value=None,
                key="customer_actual_delivery_date",
            )
            complaint_details["actual_delivery_date"] = actual_date
            delivery_date = actual_date
            st.caption(
                "NorthStar's reviewing team will verify the cause of the delay "
                "from carrier records. You only need to provide the promised and "
                "actual delivery information available to you."
            )
        if incident_type == "partial_loss":
            complaint_details["missing_items_description"] = st.text_area(
                "Missing items *", key="customer_missing_items_description"
            )
        elif incident_type == "non_delivery":
            recorded_date = st.date_input(
                "Carrier-recorded delivery date *", value=None,
                key="customer_carrier_recorded_delivery_date",
            )
            delivery_date = recorded_date
            complaint_details["carrier_recorded_delivery_date"] = recorded_date
            complaint_details["recipient_statement"] = st.checkbox(
                "I confirm that the carrier shows this parcel as delivered, "
                "but the recipient did not receive it. *",
                key="customer_recipient_statement",
            )

        if incident_type in {"parcel_damage", "lost_parcel", "partial_loss"}:
            declared_value = st.number_input(
                "Declared or purchase value *",
                min_value=0.01,
                value=None,
                step=0.01,
                format="%.2f",
                placeholder="For example, 899.00",
                key="customer_declared_value",
            )
            complaint_details["declared_value"] = declared_value

        if incident_type:
            evidence_types = st.multiselect(
                "Which evidence are you providing? (optional)",
                options=[
                    category for category in COMPLAINT_REQUIREMENTS[incident_type]["required_evidence"]
                    if category != "proof_of_value"
                ],
                format_func=lambda value: EVIDENCE_TYPE_LABELS[value],
                key="customer_evidence_types",
                help=(
                    "Select only the evidence actually included. You can submit an "
                    "incomplete claim; missing requirements will be flagged for review."
                ),
            )
            st.caption(
                "You may submit now even if some required evidence is unavailable. "
                "The reviewer will see what is missing."
            )
        if incident_type and "proof_of_value" in COMPLAINT_REQUIREMENTS[incident_type]["required_evidence"]:
            proof_of_value_files = st.file_uploader(
                "Receipts or invoices (optional)",
                type=["pdf", "jpg", "jpeg", "png"],
                accept_multiple_files=True,
                help="Use this field for proof of value. Put damage and packaging photos in Supporting evidence.",
                key="customer_proof_of_value_files",
            )
        supporting_files = st.file_uploader(
            "Supporting evidence",
            type=SUPPORTED_EVIDENCE_TYPES,
            accept_multiple_files=True,
            help=(
                "Upload up to 10 files (50 MB combined). Images: 10 MB each. "
                "Documents: 20 MB each. The evidence list above changes with the complaint."
            ),
            key="customer_evidence_files",
        )
        evidence_files = list(supporting_files) + list(proof_of_value_files)
        if proof_of_value_files:
            evidence_types = [*evidence_types, "proof_of_value"]
        additional_information = st.text_area(
            "Additional information",
            placeholder=(
                "Describe what happened and include any details that may help us "
                "review the delivery problem"
            ),
            height=160,
            key="customer_additional_information",
        )
        complaint_submitted = st.form_submit_button(
            "Submit complaint", use_container_width=True
        )

elif customer_intake_view == "submitting":
    render_claim_submission_wait()

elif customer_intake_view == "submission_unconfirmed":
    st.warning(
        "We couldn't confirm your submission. It may already be recorded. "
        "Check your case before submitting again."
    )
    st.button(
        "Return to case options",
        on_click=return_to_case_options,
        key="unconfirmed_return_to_case_options",
    )

elif customer_intake_view == "processing":
    processing_complaint = st.session_state.get("customer_complaint")
    if processing_complaint:
        st.success("Report received")
        st.markdown(
            "Your case reference is "
            f"**`{processing_complaint['case_reference']}`**. Keep this reference "
            "for future correspondence."
        )
        st.info(
            "Preparing your evidence and case details for review. This page "
            "will update automatically when preparation is complete."
        )
    else:
        st.session_state.customer_intake_view = "landing"
        st.rerun()

elif customer_intake_view == "duplicate":
    st.warning(DUPLICATE_CASE_MESSAGE)
    duplicate_case_reference = st.session_state.get("duplicate_case_reference")
    if duplicate_case_reference:
        st.markdown(
            "Your existing case reference is "
            f"**`{duplicate_case_reference}`**. Keep this reference for future "
            "correspondence."
        )
    st.button(
        "Return to homepage",
        type="primary",
        use_container_width=True,
        on_click=return_to_case_options,
        key="duplicate_return_to_homepage",
    )

else:
    submitted_complaint = st.session_state.get("customer_complaint")
    if submitted_complaint:
        processing_future = st.session_state.get("customer_processing_future")
        if processing_future is not None and processing_future.done():
            submitted_complaint = processing_future.result()
            st.session_state.customer_complaint = submitted_complaint
            st.session_state.pop("customer_processing_future", None)
        st.success("Case reported successfully")
        st.markdown(
            "We have received your delivery problem. Your case reference is "
            f"**`{submitted_complaint['case_reference']}`**. Keep this reference "
            "for future correspondence."
        )
        if (
            submitted_complaint.get("downstream_processing_status")
            == "evidence_processing_failed"
        ):
            st.warning(
                "Your report is recorded, but evidence preparation is taking "
                "longer than expected. Keep your case reference; the case can "
                "still be followed up safely."
            )
        elif processing_future is not None and not processing_future.done():
            render_customer_processing_wait()
        else:
            st.caption(
                "Your original evidence is stored securely and is available for "
                "human review."
            )
        if processing_future is None or processing_future.done():
            st.button(
                "Return to case options",
                type="primary",
                use_container_width=True,
                on_click=return_to_case_options,
                key="customer_return_near_confirmation",
            )
        handoff_receipt = submitted_complaint.get("handoff_receipt", {})
        jira_result = handoff_receipt.get("jira_result", {})
        if jira_result and not jira_result.get("title"):
            jira_result = {
                **jira_result,
                "title": (
                    f"[Customer claim] {submitted_complaint.get('complaint_type')} — "
                    f"{submitted_complaint.get('case_reference')}"
                ),
                "routing": "Saidia Logistics Incidents / Human review",
                "status": "To Do",
            }
        if jira_result:
            st.divider()
            st.success("Backend workflow completed and returned a Jira ticket.")
            case_details = handoff_receipt.get("case_details") or {
                field: submitted_complaint.get(field)
                for field in (
                    "case_reference", "tracking_number", "customer_email",
                    "complaint_type", "claimant_role", "carrier", "country",
                    "reported_at", "delivery_date", "declared_value",
                    "additional_information", "complaint_details", "evidence_types",
                )
            }
            saidia_analysis = {
                **(handoff_receipt.get("saidia_analysis") or {}),
                # Local deterministic results remain authoritative; Make returns
                # a display copy that may stringify booleans.
                **(submitted_complaint.get("case_analysis") or {}),
            }
            human_review = handoff_receipt.get("human_review") or {
                "final_decision_owner": "human_reviewer",
                "message": (
                    "Saidia prepares and grounds the case for operational review. "
                    "A human reviewer retains the final decision."
                ),
            }
            render_jira_ticket(
                jira_result,
                case_details=case_details,
                saidia_analysis=saidia_analysis,
                human_review=human_review,
                evidence=submitted_complaint.get("evidence"),
            )
            st.markdown("#### Ask Saidia about this case")
            st.caption(
                "Answers use verified case details, the structured NorthStar policy, "
                "and searchable text evidence. Images remain for human inspection."
            )
            case_chat = st.session_state.setdefault(
                "customer_case_chat_messages", []
            )
            for message in case_chat:
                with st.chat_message(message["role"]):
                    st.markdown(message["content"])
                    render_agent_trace(message.get("tool_trace"))
            st.markdown("**Suggested questions**")
            suggestion_columns = st.columns(3)
            suggestions = (
                "What evidence is still missing?",
                "Was this claim reported within the deadline?",
                "What should the reviewer verify next?",
            )
            case_question = None
            for column, suggestion in zip(suggestion_columns, suggestions):
                if column.button(
                    suggestion,
                    key=f"case_suggestion_{hashlib.sha256(suggestion.encode()).hexdigest()[:8]}",
                    use_container_width=True,
                ):
                    case_question = suggestion
            with st.form("customer_case_question_form", clear_on_submit=True):
                typed_question = st.text_input(
                    "Your question",
                    placeholder=(
                        "Ask what the policy requires or what the reviewer should verify"
                    ),
                )
                question_submitted = st.form_submit_button(
                    "Ask Saidia", use_container_width=True
                )
            if question_submitted and typed_question.strip():
                case_question = typed_question.strip()
            if case_question:
                prior_history = list(case_chat)
                case_chat.append({"role": "user", "content": case_question})
                with st.chat_message("user"):
                    st.markdown(case_question)
                with st.chat_message("assistant"):
                    with st.spinner("Checking the case and policy…"):
                        try:
                            case_result = answer_customer_case_question(
                                case_question,
                                complaint=submitted_complaint,
                                analysis=saidia_analysis,
                                chat_history=prior_history,
                                include_trace=True,
                            )
                            case_answer = case_result["answer"]
                            case_tool_trace = case_result["tool_trace"]
                        except DocumentAgentError as exc:
                            case_answer = str(exc)
                            case_tool_trace = []
                    st.markdown(case_answer)
                    render_agent_trace(case_tool_trace)
                case_chat.append({
                    "role": "assistant",
                    "content": case_answer,
                    "tool_trace": case_tool_trace,
                })
            st.caption(
                f"Event ID: `{handoff_receipt['event_id']}` · "
                f"HTTP {handoff_receipt['http_status']}"
            )
        elif (
            submitted_complaint.get("downstream_processing_status")
            == "handoff_accepted"
        ):
            st.info(
                "Make accepted the case, but its webhook response did not include "
                "a Jira issue key. Check the final Webhook Response module mapping."
            )
    else:
        st.session_state.customer_intake_view = "landing"
        st.rerun()

if customer_intake_view == "form" and complaint_submitted:
    validation_errors = validate_customer_submission(
        tracking_number,
        country,
        delivery_date,
        incident_type,
        customer_email,
        evidence_files,
        complaint_details=complaint_details,
        evidence_types=evidence_types,
        photo_evidence_files=supporting_files,
    )
    if validation_errors:
        for validation_error in validation_errors:
            st.error(validation_error)
    else:
        try:
            claim_api_url = st.secrets.get("SAIDIA_CLAIM_API_URL", os.getenv("SAIDIA_CLAIM_API_URL"))
            claim_api_token = st.secrets.get("SAIDIA_API_TOKEN", os.getenv("SAIDIA_API_TOKEN"))
        except FileNotFoundError:
            claim_api_url = os.getenv("SAIDIA_CLAIM_API_URL")
            claim_api_token = os.getenv("SAIDIA_API_TOKEN")
        if claim_api_url:
            st.session_state.customer_claim_submission = {
                "arguments": (
                    claim_api_url,
                    claim_api_token,
                    {
                        "claimant_role": claimant_role,
                        "tracking_number": tracking_number,
                        "country": country,
                        "complaint_type": incident_type,
                        "customer_email": customer_email,
                        "declared_value": declared_value,
                        "additional_information": additional_information,
                        "complaint_details": complaint_details,
                        "evidence_types": evidence_types,
                    },
                    supporting_files,
                    proof_of_value_files,
                ),
            }
            st.rerun()

        existing_case = find_active_customer_case(
            tracking_number, CONFIGURED_CARRIER
        )
        if existing_case:
            record_duplicate_submission_attempt(
                existing_case["case_reference"]
            )
            st.session_state.duplicate_case_reference = existing_case[
                "case_reference"
            ]
            st.session_state.reset_customer_form_on_rerun = True
            st.session_state.customer_intake_view = "duplicate"
            st.rerun()

        complaint = build_customer_complaint(
            claimant_role,
            tracking_number,
            country,
            delivery_date,
            declared_value,
            incident_type,
            customer_email,
            additional_information,
            evidence_files,
            complaint_details=complaint_details,
            evidence_types=evidence_types,
        )
        for item in complaint["evidence"][len(supporting_files):]:
            item["evidence_category"] = "proof_of_value"
        try:
            case_creation_started = time.perf_counter()
            create_customer_case(complaint)
            record_processing_event(
                case_reference=complaint["case_reference"],
                stage="case_creation",
                duration_ms=round(
                    (time.perf_counter() - case_creation_started) * 1000, 2
                ),
                status="completed",
            )
            complaint["downstream_processing_status"] = "processing_evidence"
            update_customer_case_status(
                complaint["case_reference"], "processing_evidence"
            )
        except DuplicateActiveShipmentError:
            existing_case = find_active_customer_case(
                tracking_number, CONFIGURED_CARRIER
            )
            if existing_case:
                record_duplicate_submission_attempt(
                    existing_case["case_reference"]
                )
                st.session_state.duplicate_case_reference = existing_case[
                    "case_reference"
                ]
            st.session_state.reset_customer_form_on_rerun = True
            st.session_state.customer_intake_view = "duplicate"
            st.rerun()
        except Exception:
            for evidence_item in complaint["evidence"]:
                evidence_item.pop("data", None)
            st.error(
                "We could not receive your report. Please check your connection "
                "and try again."
            )
        else:
            st.session_state.customer_complaint = complaint
            st.session_state.customer_processing_future = (
                get_customer_processing_executor().submit(
                    process_customer_case_in_background,
                    copy.deepcopy(complaint),
                )
            )
            st.session_state.reset_customer_form_on_rerun = True
            st.session_state.customer_intake_view = "success"
            st.rerun()

if customer_intake_view == "processing":
    complaint = st.session_state.get("customer_complaint")
    if complaint:
        try:
            complaint = complete_customer_case_processing(complaint)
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
        st.session_state.customer_complaint = complaint
        st.session_state.customer_intake_view = "success"
        st.rerun()

# Keep the existing backend workflow intact but out of the customer experience
# until customer submissions are connected to downstream processing.
if not st.session_state.get("show_internal_operations", False):
    st.stop()

with st.expander("Existing document processing", expanded=False):
    st.markdown("**📤 Upload Document**")
    uploaded_file = st.file_uploader(
        "Choose a PDF, DOCX, TXT, JPG, JPEG, or PNG file",
        type=["pdf", "txt", "docx", "jpg", "jpeg", "png"],
        key="internal_document_upload",
    )

    st.caption(
        "Images and scanned PDFs are automatically processed with OpenAI "
        "Vision when native text is unavailable."
    )

    if uploaded_file and st.button("🚀 Process Document", key="process_btn"):
        file_data = uploaded_file.getvalue()
        document_hash = hashlib.sha256(file_data).hexdigest()

        if (
            document_hash == st.session_state.get("processed_doc_hash")
        ):
            st.info("This document is already processed for the current session.")
        else:
            clear_document_session()
            st.session_state.uploaded_file_name = Path(uploaded_file.name).name
            st.session_state.uploaded_file_data = file_data
            st.session_state.processing_requested = True
            st.rerun()

    st.button(
        "❌ Clear Document",
        on_click=clear_document_session,
        key="clear_btn",
    )


# This block runs only for a newly selected document. Once complete, later
# Streamlit reruns reuse the objects stored in session_state.
if st.session_state.get("processing_requested"):
    file_name = st.session_state.uploaded_file_name
    file_data = st.session_state.uploaded_file_data
    document_hash = hashlib.sha256(file_data).hexdigest()

    st.info(f"📁 Processing `{file_name}` for the first time in this session.")
    processing_started_at = time.perf_counter()
    processing_timings = {}

    try:
        with st.status("Preparing document...", expanded=True) as status:
            status.write(
                "Uploading to S3 while extracting from the original file..."
            )
            with ThreadPoolExecutor(max_workers=2) as executor:
                upload_future = executor.submit(
                    timed_call,
                    upload_to_s3,
                    file_data,
                    file_name,
                )
                extraction_future = executor.submit(
                    timed_call,
                    process_uploaded_bytes,
                    file_data,
                    file_name,
                )
                processing_result, extraction_seconds = extraction_future.result()
                s3_object_key, upload_seconds = upload_future.result()

            processing_timings["Text extraction"] = extraction_seconds
            processing_timings["S3 upload"] = upload_seconds
            extracted_text = processing_result["text"]
            document_metadata = processing_result["metadata"]
            status.write("Saving document metadata to PostgreSQL...")

            database_started_at = time.perf_counter()
            document_id = upsert_document(
                document_hash=document_hash,
                original_file_name=file_name,
                s3_object_key=s3_object_key,
                content_type=getattr(
                    st.session_state.get("uploaded_file"),
                    "type",
                    None,
                ),
                size_bytes=len(file_data),
                document_kind=document_metadata.get("extension"),
                extraction_method=document_metadata.get("extraction_method"),
                used_vision=document_metadata.get("used_vision", False),
                page_count=document_metadata.get("page_count"),
                extracted_word_count=document_metadata.get("extracted_word_count"),
                extracted_character_count=document_metadata.get(
                    "extracted_character_count"
                ),
                extracted_text=extracted_text,
                processing_status="processed",
            )
            processing_timings["PostgreSQL persistence"] = (
                time.perf_counter() - database_started_at
            )
            if not extracted_text.strip():
                raise RuntimeError("No text could be extracted from the document.")

            status.write("Preparing searchable document chunks...")
            chunking_started_at = time.perf_counter()
            chunks = chunk_text(extracted_text)
            if not chunks:
                raise RuntimeError("The extracted document produced no text chunks.")
            processing_timings["Text chunking"] = (
                time.perf_counter() - chunking_started_at
            )

            st.session_state.processed_doc_hash = document_hash
            st.session_state.processed_file_name = file_name
            st.session_state.s3_object_key = s3_object_key
            st.session_state.document_id = document_id
            st.session_state.extracted_text = extracted_text
            st.session_state.document_metadata = document_metadata
            st.session_state.chunks = chunks
            # Build embeddings lazily on the first chat question so the Jira
            # result is not delayed by semantic-search preparation.
            st.session_state.chat_messages = []

            status.write("Analyzing the incident and preparing its case record...")
            analysis_started_at = time.perf_counter()
            try:
                incident_case = prepare_incident_case(
                    extracted_text,
                    source_file=file_name,
                    source_document_hash=document_hash,
                )
                st.session_state.incident_case = incident_case
                processing_timings["Incident analysis"] = (
                    time.perf_counter() - analysis_started_at
                )

                status.write("Routing the processed case to Make...")
                handoff_started_at = time.perf_counter()
                st.session_state.case_handoff_receipt = send_case_to_make(
                    incident_case
                )
                processing_timings["Make/Jira handoff"] = (
                    time.perf_counter() - handoff_started_at
                )
                st.session_state.incident_workflow_error = None
                st.session_state.non_incident_message = None
            except NonIncidentDocumentError as exc:
                st.session_state.non_incident_message = str(exc)
                st.session_state.incident_workflow_error = None
            except (DocumentAgentError, CaseHandoffError) as exc:
                st.session_state.incident_workflow_error = str(exc)

            processing_timings["Total"] = (
                time.perf_counter() - processing_started_at
            )
            st.session_state.processing_timings = processing_timings
            st.session_state.processing_requested = False
            status.update(label="Document processing complete", state="complete")

        st.rerun()
    except S3UploadError as exc:
        st.session_state.processing_requested = False
        st.error(f"❌ Upload to S3 failed: {exc}")
        st.stop()
    except Exception as exc:
        st.session_state.processing_requested = False
        st.error(f"❌ Document processing failed: {exc}")
        st.stop()


if st.session_state.get("processed_doc_hash"):
    file_name = st.session_state.processed_file_name
    extracted_text = st.session_state.extracted_text
    document_metadata = st.session_state.document_metadata
    chunks = st.session_state.chunks
    chat_messages = st.session_state.setdefault("chat_messages", [])

    st.success(f"✅ `{file_name}` is processed and cached for this session.")
    col1, col2, col3 = st.columns(3)
    col1.metric("Extracted characters", f"{len(extracted_text):,}")
    col2.metric("Searchable chunks", len(chunks))
    col3.metric(
        "Extraction method",
        document_metadata["extraction_method"].replace("_", " ").title(),
    )

    if document_metadata.get("used_vision"):
        st.caption(
            "OpenAI Vision was selected automatically because this document "
            "did not contain enough usable native text."
        )

    processing_timings = st.session_state.get("processing_timings", {})
    if processing_timings:
        with st.expander("⏱️ Processing performance", expanded=False):
            st.table([
                {"Stage": stage, "Seconds": f"{seconds:.2f}"}
                for stage, seconds in processing_timings.items()
            ])

    with st.expander("🧠 Preview extracted text", expanded=False):
        st.text_area(
            "Document text",
            extracted_text,
            height=300,
            disabled=True,
            key=f"preview_{st.session_state.processed_doc_hash}",
        )

    st.subheader("🎫 Incident workflow result")
    st.caption(
        "Saidia analyzes the processed document automatically and routes the "
        "operational case to Jira through Make."
    )
    incident_case = st.session_state.get("incident_case")
    if incident_case is None:
        non_incident_message = st.session_state.get("non_incident_message")
        if non_incident_message:
            st.info("No supported logistics incident was detected.")
            st.caption(non_incident_message)
            st.caption(
                "The document is still available for preview and chat. No case "
                "was sent to Make, Google Sheets, or Jira."
            )
        else:
            st.warning(
                "Document extraction completed, but incident analysis did not finish."
            )
            if st.session_state.get("incident_workflow_error"):
                st.caption(st.session_state.incident_workflow_error)
        if not non_incident_message and st.button(
            "Retry Incident Workflow",
            key="prepare_case_btn",
        ):
            with st.spinner("Retrying incident analysis and handoff..."):
                try:
                    incident_case = prepare_incident_case(
                        extracted_text,
                        source_file=file_name,
                        source_document_hash=st.session_state.processed_doc_hash,
                    )
                    st.session_state.incident_case = incident_case
                    st.session_state.case_handoff_receipt = send_case_to_make(
                        incident_case
                    )
                    st.session_state.incident_workflow_error = None
                    st.session_state.non_incident_message = None
                    st.rerun()
                except NonIncidentDocumentError as exc:
                    st.session_state.non_incident_message = str(exc)
                    st.session_state.incident_workflow_error = None
                    st.rerun()
                except (DocumentAgentError, CaseHandoffError) as exc:
                    st.session_state.incident_workflow_error = str(exc)
                    st.error(f"The incident workflow could not complete: {exc}")
    else:
        render_incident_case(incident_case)

    st.subheader("💬 Chat with this document")
    if not chat_messages:
        st.caption(
            "The document will not be uploaded or embedded again while this session remains active."
        )

    for message in chat_messages:
        with st.chat_message(message["role"]):
            st.markdown(message["content"])
            render_agent_trace(message.get("tool_trace"))

    question = st.chat_input("Ask a question about the document")
    if question:
        prior_history = list(chat_messages)
        chat_messages.append({"role": "user", "content": question})

        with st.chat_message("user"):
            st.markdown(question)

        with st.chat_message("assistant"):
            with st.spinner("The document agent is deciding what to inspect..."):
                try:
                    if not document_has_embeddings(st.session_state.document_id):
                        index_started_at = time.perf_counter()

                        embeddings = embed_chunks(chunks)

                        save_document_chunks(
                            document_id=st.session_state.document_id,
                            chunks=chunks,
                            embeddings=embeddings,
                            embedding_model=EMBEDDING_MODEL,
                        )

                        st.session_state.setdefault("processing_timings", {})[
                            "Semantic index (first chat)"
                        ] = time.perf_counter() - index_started_at
                    agent_result = run_document_agent(
                        question,
                        file_name=file_name,
                        document_metadata=document_metadata,
                        document_id=st.session_state.document_id,
                        chunks=chunks,
                        chat_history=prior_history,
                    )
                    answer = agent_result["answer"]
                    tool_trace = agent_result["tool_trace"]
                except DocumentAgentError as exc:
                    answer = f"I could not answer that question: {exc}"
                    tool_trace = []
                except Exception:
                    answer = (
                        "I could not prepare semantic search for this document. "
                        "Please try the question again."
                    )
                    tool_trace = []

            st.markdown(answer)
            render_agent_trace(tool_trace)
            chat_messages.append(
                {
                    "role": "assistant",
                    "content": answer,
                    "tool_trace": tool_trace,
                }
            )
else:
    st.info("Upload a document and select **Process Document** to begin.")
