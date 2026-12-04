"""Unit-level checks for FAC accounting tools; run in an ERPNext v15 test bench."""
import base64
import unittest
from unittest.mock import patch
from decimal import Decimal

import frappe

from abenext_ai.fac_accounting_tools import (
    BulkExportPDF, GetPrintPDF, ReconcilePayments, UploadFile,
    amount_decimal, decode_upload, matching_row, safe_name,
)


class TestFACAccountingTools(unittest.TestCase):
    def test_tool_names(self):
        self.assertEqual(
            [t().name for t in (GetPrintPDF, BulkExportPDF, UploadFile, ReconcilePayments)],
            ["get_print_pdf", "bulk_export_pdf", "upload_file", "reconcile_payments"],
        )

    def test_safe_archive_name(self):
        self.assertEqual(safe_name("../../customer/name"), "customer_name")
        self.assertNotIn("/", safe_name("a/b"))

    def test_upload_requires_real_bytes(self):
        data = b"%PDF-1.4\n"
        self.assertEqual(decode_upload("receipt.pdf", base64.b64encode(data).decode()), data)
        with self.assertRaises(frappe.ValidationError):
            decode_upload("receipt.pdf", "not-base64")
        with self.assertRaises(frappe.ValidationError):
            decode_upload("../receipt.pdf", base64.b64encode(data).decode())
        with self.assertRaises(frappe.ValidationError):
            decode_upload("receipt.pdf", base64.b64encode(b"not pdf").decode())
        with self.assertRaises(frappe.ValidationError):
            decode_upload("receipt.html", base64.b64encode(data).decode())

    def test_allocation_amount(self):
        self.assertEqual(amount_decimal("100.25"), Decimal("100.25"))
        for invalid in (0, -1, "NaN", "Infinity", None):
            with self.assertRaises(frappe.ValidationError):
                amount_decimal(invalid)

    def test_ambiguous_payment_rejected(self):
        with self.assertRaises(frappe.ValidationError):
            matching_row([1, 1], lambda r: r == 1, "Payment")

    @patch("abenext_ai.fac_accounting_tools.prepare_reconciliation")
    def test_preview_never_reconciles(self, prepare):
        from unittest.mock import Mock
        pr = Mock()
        prepare.return_value = (pr, {"payment_available": "100", "invoice_outstanding": "100"})
        result = ReconcilePayments().execute({"mode": "preview"})
        self.assertFalse(result["applied"])
        pr.reconcile.assert_not_called()

    @patch("abenext_ai.fac_accounting_tools.prepare_reconciliation")
    def test_stale_preview_never_reconciles(self, prepare):
        from unittest.mock import Mock
        pr = Mock()
        prepare.return_value = (pr, {"payment_available": "90", "invoice_outstanding": "100"})
        with self.assertRaises(frappe.ValidationError):
            ReconcilePayments().execute({"mode": "apply", "expected_payment_available": "100",
                                         "expected_invoice_outstanding": "100"})
        pr.reconcile.assert_not_called()
