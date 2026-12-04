"""FAC accounting tools for ERPNext v15. All operations run as the current user."""

import base64
import binascii
import io
import re
import zipfile
from decimal import Decimal, InvalidOperation
from urllib.parse import quote
from uuid import uuid4

import frappe
from frappe.model.meta import get_field_precision
from frappe.utils import get_url
from frappe.utils.print_format import validate_print_permission
from frappe_assistant_core.core.base_tool import BaseTool

MAX_UPLOAD = 8 * 1024 * 1024
MAX_ARCHIVE = 32 * 1024 * 1024
MAX_INVOICES = 60
INVOICE_TYPES = ("Sales Invoice", "Purchase Invoice")
ATTACH_TYPES = INVOICE_TYPES + ("Payment Entry", "Journal Entry", "Bank Transaction")
ALLOWED_SUFFIXES = (".pdf", ".xlsx", ".csv", ".jpg", ".jpeg", ".png")
STR = {"type": "string", "minLength": 1}


def schema(properties, required):
    return {"type": "object", "properties": properties, "required": required,
            "additionalProperties": False}


def require_role():
    if frappe.session.user == "Guest" or (
        frappe.session.user != "Administrator" and "Accounts Manager" not in frappe.get_roles()
    ):
        frappe.throw("Accounts Manager access required", frappe.PermissionError)


def checked_doc(doctype, name, *permissions):
    if not isinstance(name, str) or not name.strip():
        frappe.throw("A document name is required")
    doc = frappe.get_doc(doctype, name)
    for permission in permissions:
        doc.check_permission(permission)
    return doc


def safe_name(value):
    return (re.sub(r"[^A-Za-z0-9._-]+", "_", str(value)).strip("._")[:110]
            or "document")


def private_file(filename, content, target=None):
    if not frappe.has_permission("File", "create"):
        frappe.throw("File creation permission required", frappe.PermissionError)
    values = {"doctype": "File", "file_name": filename, "content": content,
              "is_private": 1, "folder": "Home"}
    if target:
        values.update(attached_to_doctype=target.doctype, attached_to_name=target.name)
    doc = frappe.get_doc(values).insert()
    if not doc.is_private or not doc.file_url.startswith("/private/files/"):
        frappe.throw("Expected a private local file; check storage configuration")
    doc.check_permission("read")
    return {"file_id": doc.name, "file_name": doc.file_name,
            "download_url": get_url() + quote(doc.file_url, safe="/"),
            "size_bytes": len(content), "requires_erp_login": True}


def render_invoice(spec):
    doctype = spec.get("doctype", "Sales Invoice")
    if doctype not in INVOICE_TYPES:
        frappe.throw("Only Sales Invoice and Purchase Invoice are supported")
    doc = checked_doc(doctype, spec.get("name"), "read", "print")
    validate_print_permission(doc)
    if doc.docstatus == 2:
        frappe.throw("Cancelled invoices cannot be exported")
    if doc.docstatus == 0 and not frappe.db.get_single_value("Print Settings", "allow_print_for_draft"):
        frappe.throw("Draft printing is disabled")
    fmt = spec.get("print_format")
    if not isinstance(fmt, str) or not fmt.strip():
        frappe.throw("Specify the approved print format for this invoice")
    if fmt != "Standard":
        format_doc = checked_doc("Print Format", fmt, "read")
        if format_doc.doc_type != doctype or format_doc.disabled:
            frappe.throw("Print format is disabled or does not match the invoice type")
    letter = doc.get("letter_head") or None
    if letter:
        lh = checked_doc("Letter Head", letter, "read")
        if lh.disabled:
            frappe.throw("The stored letterhead is disabled")
    pdf = frappe.get_print(doctype, doc.name, fmt, doc=doc, as_pdf=True,
                           letterhead=letter, no_letterhead=0)
    if not isinstance(pdf, bytes) or not pdf.startswith(b"%PDF-"):
        frappe.throw("Native print generation did not produce a PDF")
    return doc, fmt, letter, pdf


SPEC_FIELDS = {
    "doctype": {"type": "string", "enum": list(INVOICE_TYPES), "default": "Sales Invoice"},
    "name": STR,
    "print_format": {"type": "string", "description": "Finance-approved exact ERP Print Format name"},
}
SPEC = schema(SPEC_FIELDS, ["name", "print_format"])


class AccountingTool(BaseTool):
    def __init__(self):
        super().__init__()
        self.source_app = "abenext_ai"
        self.category = "read_write"


class GetPrintPDF(AccountingTool):
    def __init__(self):
        super().__init__()
        self.name = "get_print_pdf"
        self.description = (
            "Generate a native ERPNext invoice PDF with an explicitly selected approved print format "
            "and the stored letterhead. Returns a private ERP download URL requiring login. "
            "Does not submit invoices or verify previous receivables."
        )
        self.inputSchema = SPEC

    def execute(self, arguments):
        doc, fmt, letter, pdf = render_invoice(arguments)
        result = private_file(safe_name(doc.name) + "-" + uuid4().hex[:12] + ".pdf", pdf)
        return {"success": True, **result, "invoice": doc.name, "print_format": fmt,
                "letter_head": letter, "docstatus": doc.docstatus}


class BulkExportPDF(AccountingTool):
    def __init__(self):
        super().__init__()
        self.name = "bulk_export_pdf"
        self.description = (
            "Export up to 60 explicitly selected invoices as separate native PDFs in a private ZIP. "
            "Provide the approved print format for EACH invoice. All invoices must be accessible; "
            "the operation fails rather than silently skipping any invoice. Requires ERP login to download."
        )
        self.inputSchema = schema(
            {"invoices": {"type": "array", "items": SPEC, "minItems": 1, "maxItems": MAX_INVOICES}},
            ["invoices"],
        )

    def execute(self, arguments):
        specs = arguments["invoices"]
        if not isinstance(specs, list) or not 1 <= len(specs) <= MAX_INVOICES:
            frappe.throw("Choose between 1 and 60 invoices")
        seen = set()
        manifest = []
        raw_size = 0
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for index, spec in enumerate(specs, 1):
                key = (spec.get("doctype", "Sales Invoice"), spec.get("name"))
                if key in seen:
                    frappe.throw("Duplicate invoice in export request")
                seen.add(key)
                doc, fmt, letter, pdf = render_invoice(spec)
                raw_size += len(pdf)
                if raw_size > MAX_ARCHIVE:
                    frappe.throw("Export exceeds size limit; split into smaller batches")
                party = doc.get("customer_name") or doc.get("supplier_name") or ""
                path = (safe_name(doc.posting_date) + "/" + str(index).zfill(2) + "-" +
                        safe_name(party) + "-" + safe_name(doc.name) + ".pdf")
                archive.writestr(path, pdf)
                manifest.append({"invoice": doc.name, "doctype": doc.doctype, "pdf": path,
                                 "print_format": fmt, "letter_head": letter})
            archive.writestr("manifest.json", frappe.as_json(manifest))
        result = private_file("invoice-export-" + uuid4().hex[:12] + ".zip", stream.getvalue())
        return {"success": True, **result, "invoice_count": len(manifest), "invoices": manifest}


def decode_upload(filename, encoded):
    if not isinstance(filename, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._()-]{0,179}", filename):
        frappe.throw("Invalid filename; use a simple basename")
    suffix = "." + filename.rsplit(".", 1)[-1].lower()
    if suffix not in ALLOWED_SUFFIXES:
        frappe.throw("Unsupported file extension")
    if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_UPLOAD + 2) // 3):
        frappe.throw("Upload exceeds 8 MiB or is not base64 text")
    try:
        content = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        frappe.throw("Invalid base64 content")
    if not content or len(content) > MAX_UPLOAD:
        frappe.throw("Invalid file size")
    signatures = {".pdf": b"%PDF-", ".xlsx": b"PK\\x03\\x04",
                  ".jpg": b"\\xff\\xd8\\xff", ".jpeg": b"\\xff\\xd8\\xff",
                  ".png": b"\\x89PNG\\r\\n\\x1a\\n"}
    if suffix in signatures and not content.startswith(signatures[suffix]):
        frappe.throw("File content does not match extension")
    if suffix == ".csv":
        try:
            content.decode("utf-8-sig")
        except UnicodeError:
            frappe.throw("CSV must be UTF-8 text")
        if b"\\x00" in content:
            frappe.throw("Invalid CSV content")
    if suffix == ".xlsx":
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                names = set(archive.namelist())
                if not {"[Content_Types].xml", "xl/workbook.xml"}.issubset(names):
                    frappe.throw("Not an XLSX workbook")
                if sum(x.file_size for x in archive.infolist()) > 100 * MAX_UPLOAD:
                    frappe.throw("Expanded workbook exceeds size limit")
        except zipfile.BadZipFile:
            frappe.throw("Invalid XLSX archive")
    return content


class UploadFile(AccountingTool):
    def __init__(self):
        super().__init__()
        self.name = "upload_file"
        self.description = (
            "Attach actual supplied file bytes (standard base64, up to 8 MiB) to a named accounting "
            "document as a private ERP File. Does not accept file URLs or invent bytes from chat IDs. "
            "Only use for a user-approved attachment. FAC audit retention may include input data."
        )
        self.inputSchema = schema({
            "doctype": {"type": "string", "enum": list(ATTACH_TYPES)},
            "name": STR, "filename": STR,
            "content_base64": {"type": "string", "description": "Actual base64-encoded bytes"},
        }, ["doctype", "name", "filename", "content_base64"])
        self.confirmation_verb = "Attach"

    def confirmation(self, arguments):
        return "Attach the supplied file to the selected accounting document?"

    def execute(self, arguments):
        doctype = arguments["doctype"]
        if doctype not in ATTACH_TYPES:
            frappe.throw("Unsupported attachment target")
        target = checked_doc(doctype, arguments["name"], "read", "write")
        if target.docstatus == 2:
            frappe.throw("Cannot attach to a cancelled voucher")
        content = decode_upload(arguments["filename"], arguments["content_base64"])
        result = private_file(arguments["filename"], content, target=target)
        return {"success": True, **result, "attached_to_doctype": doctype,
                "attached_to_name": target.name}


def amount_decimal(value):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        frappe.throw("Invalid allocation amount")
    if not result.is_finite() or result <= 0:
        frappe.throw("Allocation amount must be positive and finite")
    return result


def matching_row(rows, predicate, label):
    matches = [r for r in rows if predicate(r)]
    if len(matches) != 1:
        frappe.throw(label + " is not uniquely available; refresh and review the native reconciliation list")
    return matches[0]


def prepare_reconciliation(args):
    require_role()
    if not frappe.has_permission("Payment Reconciliation", "write"):
        frappe.throw("Payment Reconciliation write permission required", frappe.PermissionError)
    company = checked_doc("Company", args["company"], "read")
    party_type = args["party_type"]
    if party_type not in ("Customer", "Supplier"):
        frappe.throw("Only Customer and Supplier reconciliation are supported")
    party = checked_doc(party_type, args["party"], "read")
    account = checked_doc("Account", args["account"], "read")
    expected_type = "Receivable" if party_type == "Customer" else "Payable"
    if account.company != company.name or account.account_type != expected_type or account.is_group:
        frappe.throw("Account must be a ledger receivable/payable account of the selected company")
    invoice_type = "Sales Invoice" if party_type == "Customer" else "Purchase Invoice"
    payment_type = args["payment_type"]
    if payment_type not in ("Payment Entry", "Journal Entry"):
        frappe.throw("Only existing Payment Entry and Journal Entry allocations are supported")
    invoice = checked_doc(invoice_type, args["invoice"], "read", "write")
    payment = checked_doc(payment_type, args["payment"], "read", "write")
    if invoice.docstatus != 1 or payment.docstatus != 1 or invoice.is_return:
        frappe.throw("Use submitted non-return invoices and submitted payments only")
    party_field = "customer" if party_type == "Customer" else "supplier"
    invoice_account = invoice.debit_to if party_type == "Customer" else invoice.credit_to
    if invoice.company != company.name or invoice.get(party_field) != party.name or invoice_account != account.name:
        frappe.throw("Invoice company, party or receivable/payable account does not match")
    if payment.company != company.name:
        frappe.throw("Payment company does not match")
    if payment_type == "Payment Entry":
        expected_direction = "Receive" if party_type == "Customer" else "Pay"
        payment_account = payment.paid_from if party_type == "Customer" else payment.paid_to
        if (payment.party_type != party_type or payment.party != party.name or
                payment.payment_type != expected_direction or payment_account != account.name):
            frappe.throw("Payment Entry party, direction or account does not match")
    pr = frappe.get_doc("Payment Reconciliation")
    pr.update({"company": company.name, "party_type": party_type, "party": party.name,
               "receivable_payable_account": account.name, "payment_name": payment.name,
               "invoice_name": invoice.name, "payment_limit": 100, "invoice_limit": 100})
    pr.get_unreconciled_entries()
    pay = matching_row(pr.payments, lambda r: r.reference_type == payment_type and
                       r.reference_name == payment.name and
                       (not args.get("payment_row") or r.reference_row == args["payment_row"]), "Payment")
    inv = matching_row(pr.invoices, lambda r: r.invoice_type == invoice_type and
                       r.invoice_number == invoice.name, "Invoice")
    if pay.currency and pay.currency != account.account_currency:
        frappe.throw("Payment currency differs from the selected ledger account")
    if inv.currency and inv.currency != account.account_currency:
        frappe.throw("Invoice currency differs from the selected ledger account")
    amount = amount_decimal(args["amount"])
    precision = get_field_precision(frappe.get_meta("Payment Reconciliation Allocation").get_field("allocated_amount"),
                                    currency=account.account_currency)
    quantum = Decimal(1).scaleb(-precision)
    if amount.quantize(quantum) != amount:
        frappe.throw("Amount exceeds the ledger currency precision")
    payment_available = amount_decimal(pay.amount)
    invoice_available = amount_decimal(inv.outstanding_amount)
    if amount > min(payment_available, invoice_available):
        frappe.throw("Allocation exceeds available payment or invoice outstanding")
    inv_arg = inv.as_dict()
    inv_arg["outstanding_amount"] = float(amount)
    pr.allocate_entries(frappe._dict({"invoices": [inv_arg], "payments": [pay.as_dict()]}))
    if len(pr.allocation) != 1:
        frappe.throw("Native reconciliation did not produce exactly one allocation")
    alloc = pr.allocation[0]
    if Decimal(str(alloc.allocated_amount)) != amount or alloc.reference_name != payment.name or alloc.invoice_number != invoice.name:
        frappe.throw("Native allocation differs from the requested amount or references")
    if alloc.get("difference_amount"):
        frappe.throw("Exchange gain/loss requires separate review; automatic reconciliation not supported")
    result = {"company": company.name, "party_type": party_type, "party": party.name,
              "account": account.name, "currency": account.account_currency,
              "payment": payment.name, "payment_row": pay.reference_row,
              "invoice": invoice.name, "amount": str(amount),
              "payment_available": str(payment_available), "invoice_outstanding": str(invoice_available)}
    return pr, result


class ReconcilePayments(AccountingTool):
    def __init__(self):
        super().__init__()
        self.name = "reconcile_payments"
        self.category = "privileged"
        self.description = (
            "Preview or apply ONE explicit allocation of an existing submitted Payment Entry or Journal Entry "
            "against a submitted customer/supplier invoice, in the ledger account currency. "
            "Use mode preview first. Apply only with explicit user approval and exact preview balances. "
            "No automatic FIFO, credit notes, write-offs, new receipts or FX differences."
        )
        self.inputSchema = schema({
            "company": STR, "party_type": {"type": "string", "enum": ["Customer", "Supplier"]},
            "party": STR, "account": STR,
            "payment_type": {"type": "string", "enum": ["Payment Entry", "Journal Entry"]},
            "payment": STR, "payment_row": {"type": "string"}, "invoice": STR,
            "amount": {"type": "number", "exclusiveMinimum": 0},
            "mode": {"type": "string", "enum": ["preview", "apply"], "default": "preview"},
            "expected_payment_available": {"type": "string"},
            "expected_invoice_outstanding": {"type": "string"},
        }, ["company", "party_type", "party", "account", "payment_type", "payment", "invoice", "amount"])
        self.confirmation_verb = "Reconcile"

    def confirmation(self, arguments):
        if isinstance(arguments, dict) and arguments.get("mode") == "apply":
            return "Apply the explicitly selected payment allocation to the submitted invoice?"
        return None

    def execute(self, arguments):
        mode = arguments.get("mode", "preview")
        if mode not in ("preview", "apply"):
            frappe.throw("Invalid reconciliation mode")
        pr, result = prepare_reconciliation(arguments)
        if mode == "preview":
            return {"success": True, "applied": False, **result}
        if (amount_decimal(arguments.get("expected_payment_available")) != Decimal(result["payment_available"]) or
                amount_decimal(arguments.get("expected_invoice_outstanding")) != Decimal(result["invoice_outstanding"])):
            frappe.throw("Balances changed or preview confirmation missing; preview again")
        pr.reconcile()
        remaining = [r for r in pr.invoices if r.invoice_number == result["invoice"]]
        outstanding_after = Decimal(str(remaining[0].outstanding_amount)) if remaining else Decimal(0)
        if outstanding_after != Decimal(result["invoice_outstanding"]) - Decimal(result["amount"]):
            frappe.throw("Native post-reconciliation balance did not match expected result")
        return {"success": True, "applied": True, **result,
                "invoice_outstanding_after": str(outstanding_after)}
