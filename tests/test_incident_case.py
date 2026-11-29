import unittest

from incident_case import build_case_id, build_incident_case


FACTS = {
    "incident_id": "INC-002",
    "tracking_number": "NSP-FR-20260809-7821",
    "carrier": "NorthStar Parcel",
    "country": "France",
    "incident_type": "parcel_damage",
    "delivery_date": "2026-08-09",
    "reported_date": "2026-08-14",
    "declared_value": "EUR 89.90",
    "evidence_supplied": [
        "Commercial invoice",
        "Photograph of the damaged item",
    ],
    "factual_summary": "Two glass jars were reported broken on arrival.",
    "unresolved_fields": [],
}

POLICY_RESULT = {
    "match_count": 1,
    "policies": [
        {
            "policy_id": "northstar-parcel-damage-eu-v1",
            "title": "NorthStar Parcel EU Damage Claim Policy",
            "effective_date": "2026-01-01",
            "reporting_window_days": 7,
            "deadline_basis": "calendar days after delivery",
            "handling_guidance": ["Require human review."],
            "required_evidence": [
                "tracking number",
                "delivery date",
                "damage report date",
                "commercial invoice or other proof of value",
                "photograph of the damaged item",
                "photograph of the external packaging",
            ],
            "fictional_evaluation_policy": True,
        }
    ],
}


class IncidentCaseTests(unittest.TestCase):
    def test_customer_parcel_contents_are_checked_as_structured_intake(self):
        requirement = "description of the parcel contents"
        facts = {
            **FACTS,
            "incident_type": "lost_parcel",
            "evidence_supplied": ["Commercial invoice", requirement],
        }
        policy_result = {"policies": [{
            **POLICY_RESULT["policies"][0],
            "required_evidence": [requirement],
        }]}
        for description, missing in (("Two iPhone 17 Pro Max devices", []),
                                     ("   ", [requirement])):
            with self.subTest(description=description):
                case = build_incident_case(
                    facts,
                    source_file="customer-submission",
                    source_document_hash="case-test",
                    policy_result=policy_result,
                    complaint_details={"package_contents_description": description},
                )
                self.assertEqual(case.missing_required_evidence, missing)

    def test_case_id_is_stable_for_same_document_and_incident(self):
        first = build_case_id("abc123", "INC-002")
        second = build_case_id("abc123", "inc-002")
        self.assertEqual(first, second)
        self.assertTrue(first.startswith("case-"))

    def test_policy_deadline_and_missing_evidence_are_deterministic(self):
        incident_case = build_incident_case(
            FACTS,
            source_file="INC-002.pdf",
            source_document_hash="abc123",
            policy_result=POLICY_RESULT,
        )

        self.assertEqual(incident_case.claim_deadline, "2026-08-16")
        self.assertEqual(incident_case.policy_effective_date, "2026-01-01")
        self.assertEqual(incident_case.reporting_window_days, 7)
        self.assertEqual(
            incident_case.deadline_basis,
            "calendar days after delivery",
        )
        self.assertEqual(incident_case.handling_guidance, ["Require human review."])
        self.assertTrue(incident_case.reported_on_time)
        self.assertEqual(
            incident_case.missing_required_evidence,
            ["photograph of the external packaging"],
        )
        self.assertEqual(incident_case.schema_version, "2.0")
        self.assertNotIn("approval_status", incident_case.to_dict())

    def test_declared_value_alone_is_not_proof_of_value(self):
        facts_without_invoice = dict(FACTS)
        facts_without_invoice["evidence_supplied"] = [
            "Photograph of damaged items"
        ]
        incident_case = build_incident_case(
            facts_without_invoice,
            source_file="INC-002.pdf",
            source_document_hash="abc123",
            policy_result=POLICY_RESULT,
        )

        self.assertIn(
            "commercial invoice or other proof of value",
            incident_case.missing_required_evidence,
        )

    def test_normalized_delivery_date_satisfies_specific_date_requirement(self):
        late_policy = {
            "match_count": 1,
            "policies": [{
                "policy_id": "northstar-late-delivery-eu-v1",
                "title": "NorthStar Parcel EU Late Delivery Claim Policy",
                "effective_date": "2026-01-01",
                "reporting_window_days": 14,
                "deadline_basis": "calendar days after actual delivery",
                "handling_guidance": ["Require human review."],
                "required_evidence": [
                    "tracking number",
                    "actual delivery date",
                    "evidence of the promised delivery date",
                ],
                "fictional_evaluation_policy": True,
            }],
        }
        facts = {
            **FACTS,
            "incident_type": "late_delivery",
            "evidence_supplied": ["evidence of the promised delivery date"],
        }

        incident_case = build_incident_case(
            facts,
            source_file="late-delivery.json",
            source_document_hash="late-delivery",
            policy_result=late_policy,
        )

        self.assertEqual(incident_case.missing_required_evidence, [])

    def test_complete_but_late_case_does_not_request_evidence_again(self):
        facts = dict(FACTS)
        facts["reported_date"] = "2026-08-20"
        facts["evidence_supplied"] = [
            "commercial invoice or other proof of value",
            "photograph of the damaged item",
            "photograph of the external packaging",
        ]
        incident_case = build_incident_case(
            facts,
            source_file="complete-late-case.pdf",
            source_document_hash="complete-late-case",
            policy_result=POLICY_RESULT,
        )

        self.assertEqual(incident_case.missing_required_evidence, [])
        self.assertFalse(incident_case.reported_on_time)
        self.assertIn("evidence appears complete", incident_case.recommended_next_action)
        self.assertIn(
            "submitted 4 days after the 2026-08-16 deadline",
            incident_case.recommended_next_action,
        )
        self.assertNotIn("Request the missing", incident_case.recommended_next_action)

    def test_missing_evidence_recommendation_does_not_repeat_assessment(self):
        incident_case = build_incident_case(
            FACTS,
            source_file="missing-evidence.pdf",
            source_document_hash="missing-evidence",
            policy_result=POLICY_RESULT,
        )

        self.assertTrue(incident_case.reported_on_time)
        self.assertTrue(incident_case.missing_required_evidence)
        self.assertEqual(
            incident_case.recommended_next_action,
            "Request the missing required evidence from the complainant before "
            "completing the claim review.",
        )
        self.assertNotIn("Evidence recorded", incident_case.recommended_next_action)
        self.assertNotIn("filing timeliness", incident_case.recommended_next_action)

    def test_late_missing_evidence_recommendation_includes_exact_delay(self):
        facts = dict(FACTS)
        facts["reported_date"] = "2026-08-21"
        incident_case = build_incident_case(
            facts,
            source_file="late-missing-evidence.pdf",
            source_document_hash="late-missing-evidence",
            policy_result=POLICY_RESULT,
        )

        self.assertFalse(incident_case.reported_on_time)
        self.assertEqual(
            incident_case.recommended_next_action,
            "Request the missing required evidence from the complainant before "
            "completing the claim review. The report was submitted 5 days after "
            "the 2026-08-16 deadline; determine whether a documented late-filing "
            "exception applies.",
        )

if __name__ == "__main__":
    unittest.main()
