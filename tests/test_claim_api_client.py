from datetime import date
from io import BytesIO
from unittest.mock import Mock, patch

import pytest

from claim_api_client import ClaimApiDuplicate, send_claim


def test_form_submission_preserves_receipt_label_and_server_case_reference():
    receipt = BytesIO(b"test")
    receipt.name = "receipt.png"
    form = {
        "claimant_role": "Recipient",
        "declared_value": 5.0,
        "complaint_details": {"expected_delivery_date": date(2026, 9, 28), "declared_value": 5.0},
    }
    response = Mock(status_code=201)
    response.json.return_value = {"case": {"case_reference": "CASE-AZURE"}}
    with patch("claim_api_client.requests.post", return_value=response) as post:
        case = send_claim("https://api.example.com", "test-token", form, [], [receipt])
    assert case["case_reference"] == "CASE-AZURE"
    payload = post.call_args.kwargs["json"]
    assert payload["declared_value"] == "5.0"
    assert payload["complaint_details"] == {"expected_delivery_date": "2026-09-28"}
    assert payload["attachments"][0]["proof_of_value"] is True
    post.assert_called_once()


def test_duplicate_returns_existing_reference_without_retry():
    response = Mock(status_code=409)
    response.json.return_value = {"detail": {"case_reference": "CASE-EXISTING"}}
    form = {"claimant_role": "Recipient", "declared_value": "", "complaint_details": {}}
    with (
        patch("claim_api_client.requests.post", return_value=response) as post,
        pytest.raises(ClaimApiDuplicate) as error,
    ):
        send_claim("https://api.example.com", "test-token", form, [], [])
    assert error.value.case_reference == "CASE-EXISTING"
    post.assert_called_once()
