import base64
import os
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from saidia_api import app


class SaidiaApiTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.config = patch.dict(os.environ, {"SAIDIA_API_TOKEN": "local-test-token"})
        self.config.start()
        self.addCleanup(self.config.stop)
        self.headers = {"Authorization": "Bearer local-test-token"}
        self.payload = {
            "claimant_role": "recipient",
            "tracking_number": "SAIDIA-API-TEST",
            "country": "Germany",
            "complaint_type": "lost_parcel",
            "customer_email": "test@example.com",
            "declared_value": "2900.00",
            "complaint_details": {
                "expected_delivery_date": "2026-09-28",
                "tracking_status": "in transit",
                "package_contents_description": "Two test phones",
            },
        }

    def test_receipt_is_routed_with_the_case_and_jira_key(self):
        self.payload["attachments"] = [{
            "name": "receipt.png",
            "content_base64": base64.b64encode(b"synthetic evidence").decode(),
            "proof_of_value": True,
        }]
        process = Mock(return_value={
            "downstream_processing_status": "handoff_accepted",
            "handoff_receipt": {"jira_result": {"issue_key": "KAN-62"}},
        })
        database = self.fake_database()
        with patch.dict(sys.modules, {
            "database": database,
            "customer_processing": SimpleNamespace(process_customer_case_in_background=process),
        }):
            response = self.client.post("/claims", json=self.payload, headers=self.headers)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["jira_issue_key"], "KAN-62")
        complaint = process.call_args.args[0]
        self.assertEqual(complaint["evidence"][0]["evidence_category"], "proof_of_value")
        self.assertEqual(complaint["evidence_types"], ["proof_of_value"])
        self.assertEqual(complaint["delivery_date"], "2026-09-28")
        database.create_customer_case.assert_called_once_with(complaint)

    def test_duplicate_does_not_create_or_process_another_case(self):
        database = self.fake_database({"case_reference": "CASE-EXISTING"})
        process = Mock()
        with patch.dict(sys.modules, {
            "database": database,
            "customer_processing": SimpleNamespace(process_customer_case_in_background=process),
        }):
            response = self.client.post("/claims", json=self.payload, headers=self.headers)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["case_reference"], "CASE-EXISTING")
        database.create_customer_case.assert_not_called()
        process.assert_not_called()

    def test_form_response_omits_storage_keys_and_processing_errors(self):
        process = Mock(return_value={
            "downstream_processing_status": "handoff_accepted",
            "processing_error": "Internal details",
            "evidence": [{
                "file_name": "receipt.png",
                "processing_status": "ready_for_human_review",
                "s3_object_key": "azure-blob:private",
                "data": b"private",
            }],
            "handoff_receipt": {"jira_result": {"issue_key": "KAN-62"}},
        })
        with patch.dict(sys.modules, {
            "database": self.fake_database(),
            "customer_processing": SimpleNamespace(process_customer_case_in_background=process),
        }):
            response = self.client.post(
                "/claims?include_case=true", json=self.payload, headers=self.headers,
            )
        self.assertEqual(response.status_code, 201)
        case = response.json()["case"]
        self.assertEqual(case["handoff_receipt"]["jira_result"]["issue_key"], "KAN-62")
        self.assertEqual(case["evidence"][0]["file_name"], "receipt.png")
        self.assertNotIn("processing_error", case)
        self.assertNotIn("s3_object_key", case["evidence"][0])
        self.assertNotIn("data", case["evidence"][0])

    def test_unauthenticated_or_incomplete_claim_never_reaches_storage(self):
        with patch("saidia_api.submit_case") as submit:
            self.assertEqual(self.client.post("/claims", json=self.payload).status_code, 401)
            self.payload["complaint_details"].pop("package_contents_description")
            response = self.client.post("/claims", json=self.payload, headers=self.headers)
            self.assertEqual(response.status_code, 422)
            submit.assert_not_called()

    @staticmethod
    def fake_database(existing_case=None):
        return SimpleNamespace(
            DuplicateActiveShipmentError=type("DuplicateActiveShipmentError", (Exception,), {}),
            create_customer_case=Mock(),
            find_active_customer_case=Mock(return_value=existing_case),
            record_duplicate_submission_attempt=Mock(),
        )
