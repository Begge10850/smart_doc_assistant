"""Submit the Streamlit claim form to the configured Saidia API."""

import base64
from datetime import date
from urllib.parse import urlsplit

import requests


class ClaimApiError(RuntimeError):
    """The result of a submission could not be confirmed."""


class ClaimApiDuplicate(ClaimApiError):
    def __init__(self, case_reference):
        super().__init__("An active case already exists for this shipment.")
        self.case_reference = case_reference


def send_claim(api_url, token, form, supporting_files, proof_of_value_files):
    url = urlsplit(api_url)
    if (
        url.scheme != "https" or not url.hostname or url.username
        or url.query or url.fragment or not token
    ):
        raise ClaimApiError("The claim API connection is incomplete.")
    attachments = [
        {
            "name": item.name,
            "content_base64": base64.b64encode(item.getvalue()).decode("ascii"),
            "proof_of_value": is_receipt,
        }
        for group, is_receipt in ((supporting_files, False), (proof_of_value_files, True))
        for item in group
    ]
    details = {
        key: value.isoformat() if isinstance(value, date) else value
        for key, value in form["complaint_details"].items()
        if key != "declared_value"
    }
    payload = {
        **form,
        "claimant_role": form["claimant_role"].lower(),
        "declared_value": str(form["declared_value"] or ""),
        "complaint_details": details,
        "attachments": attachments,
    }
    try:
        response = requests.post(
            f"{api_url.rstrip('/')}/claims",
            params={"include_case": "true"},
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
            timeout=(10, 245),
            allow_redirects=False,
        )
        result = response.json()
    except (requests.RequestException, ValueError):
        raise ClaimApiError("The claim service did not confirm the submission.") from None
    if not isinstance(result, dict):
        raise ClaimApiError("The claim service did not confirm the submission.")
    detail = result.get("detail")
    if response.status_code == 409 and isinstance(detail, dict) and detail.get("case_reference"):
        raise ClaimApiDuplicate(detail["case_reference"])
    if response.status_code == 201 and isinstance(result.get("case"), dict):
        if result["case"].get("case_reference"):
            return result["case"]
    raise ClaimApiError("The claim service did not confirm the submission.")
