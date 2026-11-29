import unittest
from unittest.mock import Mock

from receipt_ocr import read_receipt_total, receipt_value_comparison


class ReceiptOcrTests(unittest.TestCase):
    def test_receipt_bytes_and_extracted_amount(self):
        analyze = Mock(return_value={"ExpenseDocuments": [{"SummaryFields": [
            {"Type": {"Text": "TAX"}, "ValueDetection": {"Text": "5.00"}},
            {"Type": {"Text": "TOTAL"}, "ValueDetection": {
                "Text": "€84,50", "Confidence": 98.2,
            }, "Currency": {"Code": "EUR"}},
        ]}]})
        result = read_receipt_total(b"receipt bytes", "receipt.png", analyze_expense=analyze)
        analyze.assert_called_once_with(Document={"Bytes": b"receipt bytes"})
        self.assertEqual(result["status"], "extracted_pending_review")
        self.assertEqual(result["confidence"], 98.2)
        self.assertEqual(receipt_value_comparison(result["total_text"], "EUR", "84.50"), "match")
        self.assertEqual(receipt_value_comparison(result["total_text"], "EUR", "89.00"), "different")

    def test_missing_or_ambiguous_total_needs_review(self):
        analyze = Mock(return_value={"ExpenseDocuments": [{"SummaryFields": []}]})
        result = read_receipt_total(b"receipt", "receipt.jpg", analyze_expense=analyze)
        self.assertEqual(result["status"], "manual_review")
        self.assertEqual(receipt_value_comparison("84.50", None, "84.50"), "manual_review")
        self.assertEqual(receipt_value_comparison("3,000.00", "EUR", "3000.00"), "manual_review")

    def test_unsupported_or_oversized_files_do_not_call_aws(self):
        analyze = Mock()
        for name, data in (("proof.txt", b"text"), ("receipt.png", b"x" * (5 * 1024 * 1024 + 1))):
            with self.subTest(name=name):
                result = read_receipt_total(data, name, analyze_expense=analyze)
                self.assertEqual(result["status"], "manual_review")
        analyze.assert_not_called()
