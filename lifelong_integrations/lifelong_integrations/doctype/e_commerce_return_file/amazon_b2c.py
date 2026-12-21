# Copyright (c) 2026, Lifelong and contributors
# For license information, please see license.txt

"""Amazon B2C: FC removals from the Amazon MTR Stock Transfer report.

Amazon moves stock out of its FBA warehouses back to a Lifelong warehouse and issues the invoice
(FC_REMOVAL) itself; an invoice it withdraws comes back as FC_REMOVAL-Cancel. Only these two
transaction types are kept from the report.

- Import: one row per invoice line. Return ID = Invoice Number (one Amazon invoice is dispatched
  and inwarded once). A row already present in another Amazon B2C file (same type, invoice,
  ASIN and Transaction Id) is Duplicate. A cancel row and the removal row it withdraws (same
  invoice + ASIN + qty, in any file) are both Netted Off while no Delivery Note exists for it.
- "Create Delivery Notes" sends every removal invoice to the Finance site, which creates a draft
  Delivery Note (and, on submit, the Sales Invoice); the rows carry Dispatch Status / Delivery Note
  / Sales Invoice, kept in step by the Finance site (api.ecommerce_return.update_dispatch_status).
- The Finance E-Commerce Return then inwards an invoice (internal Purchase Receipt from the DN)
  by Invoice Number, through the same get_rows / claim_rows API as the Amazon VC returns.
"""

import frappe
import requests
from frappe import _
from frappe.utils import cint, cstr, flt, now_datetime

B2C = "Amazon B2C"
REMOVAL = "FC_REMOVAL"
CANCEL = "FC_REMOVAL-Cancel"
TRANSACTION_TYPES = (REMOVAL, CANCEL)
ROW = "E-Commerce Return File Item"
PARENT = "E-Commerce Return File"

# lower-cased MTR header -> (fieldname, fieldtype); Country columns are left out
COLUMN_MAP = {
	"gstin of receiver": ("gstin_of_receiver", "Data"),
	"transaction type": ("document_type", "Data"),
	"transaction id": ("shipment_id", "Data"),
	"order id": ("purchase_order", "Data"),
	"ship from fc": ("ship_from_fc", "Data"),
	"ship from city": ("ship_from_city", "Data"),
	"ship from state": ("ship_from_state", "Data"),
	"ship from postal code": ("ship_from_postal_code", "Data"),
	"ship to fc": ("ship_to_fc", "Data"),
	"ship to city": ("ship_to_city", "Data"),
	"ship to state": ("ship_to_state", "Data"),
	"ship to postal code": ("ship_to_postal_code", "Data"),
	"invoice number": ("document_number", "Data"),
	"invoice date": ("document_date", "Date"),
	"invoice value": ("total_amount", "Currency"),
	"asin": ("asin", "Data"),
	"sku": ("sku", "Data"),
	"quantity": ("quantity", "Float"),
	"hsn code": ("hsn", "Data"),
	"taxable value": ("taxable_value", "Currency"),
	"igst rate": ("igst_tax_rate", "Float"),
	"igst amount": ("igst_tax_amount", "Currency"),
	"sgst rate": ("sgst_tax_rate", "Float"),
	"sgst amount": ("sgst_tax_amount", "Currency"),
	"utgst rate": ("utgst_tax_rate", "Float"),
	"utgst amount": ("utgst_tax_amount", "Currency"),
	"cgst rate": ("cgst_tax_rate", "Float"),
	"cgst amount": ("cgst_tax_amount", "Currency"),
	"compensatory cess rate": ("cess_tax_rate", "Float"),
	"compensatory cess amount": ("cess_tax_amount", "Currency"),
	"gstin of supplier": ("gstin_of_supplier", "Data"),
	"irn number": ("irn_number", "Data"),
	"irn filing status": ("irn_filing_status", "Data"),
	"irn date": ("irn_date", "Datetime"),
	"irn error code": ("irn_error_code", "Data"),
}
REQUIRED_COLUMNS = (
	"transaction type",
	"transaction id",
	"invoice number",
	"asin",
	"quantity",
	"ship from fc",
	"gstin of supplier",
	"gstin of receiver",
)
# Excel scientific notation destroys these digits: the upload is refused
STRICT_ID_FIELDS = ("shipment_id", "purchase_order", "ship_from_postal_code", "ship_to_postal_code")
RATE_FIELDS = ("igst_tax_rate", "sgst_tax_rate", "utgst_tax_rate", "cgst_tax_rate", "cess_tax_rate")

# Dispatch statuses that hold an invoice's Delivery Note
DISPATCH_ACTIVE = ("Creating", "Draft", "Submitted")
FINANCE_METHOD = "lifelong_automation.lifelong_automation.doctype.e_commerce_return.amazon_b2c.create_removal_delivery_note"
MAX_INVOICES_PER_RUN = 500


def keep_row(row):
	"""Only FC removals (and their cancellations) are imported."""
	return cstr(row.get("document_type")).strip() in TRANSACTION_TYPES


def prepare_row(row):
	"""Normalise one imported MTR row (Return ID = Invoice Number, GST rates in %)."""
	row["document_type"] = cstr(row.get("document_type")).strip()
	row["return_id"] = cstr(row.get("document_number")).strip() or None
	for fieldname in ("gstin_of_supplier", "gstin_of_receiver", "ship_from_fc", "asin"):
		if row.get(fieldname):
			row[fieldname] = cstr(row[fieldname]).strip().upper()
	for fieldname in RATE_FIELDS:
		rate = flt(row.get(fieldname))
		if 0 < rate <= 1:  # the MTR report gives 0.18 for 18 %
			row[fieldname] = flt(rate * 100, 3)
	if row["document_type"] == CANCEL:
		row["dispatch_status"] = "Not Required"
	return row


def row_errors(row, line_no):
	errors = []
	for fieldname, label in (
		("document_number", _("Invoice Number")),
		("asin", _("ASIN")),
		("ship_from_fc", _("Ship From FC")),
		("gstin_of_supplier", _("Gstin Of Supplier")),
		("gstin_of_receiver", _("Gstin Of Receiver")),
	):
		if not row.get(fieldname):
			errors.append(_("Row {0}: {1} is mandatory").format(line_no, label))
	if flt(row.get("quantity")) <= 0:
		errors.append(_("Row {0}: Quantity must be greater than zero").format(line_no))
	return errors


def row_key(row):
	return (
		cstr(row.get("document_type")),
		cstr(row.get("document_number")),
		cstr(row.get("asin")),
		cstr(row.get("shipment_id")),
	)


def mark_duplicates(rows, current_file):
	"""A row already in another Amazon B2C file is Duplicate; returns how many."""
	invoices = sorted({cstr(r.get("document_number")) for r in rows if r.get("document_number")})
	existing = {}
	for start in range(0, len(invoices), 1000):
		for r in frappe.db.sql(
			f"""select i.parent, i.document_type, i.document_number, i.asin, i.shipment_id
			from `tab{ROW}` i join `tab{PARENT}` f on f.name = i.parent
			where i.parenttype = %(parent)s and f.return_from = %(b2c)s and i.document_number in %(invoices)s
				and i.parent != %(current)s and i.status != 'Duplicate'
			for update""",
			{"parent": PARENT, "b2c": B2C, "invoices": invoices[start : start + 1000], "current": current_file or ""},
			as_dict=True,
		):
			existing.setdefault(row_key(r), set()).add(r.parent)
	duplicates = 0
	for row in rows:
		files = existing.get(row_key(row))
		if files:
			row["status"] = "Duplicate"
			row["duplicate_of"] = ", ".join(sorted(files))[:140]
			row["dispatch_status"] = None
			duplicates += 1
	return duplicates


def net_off(doc, rows):
	"""Pair FC_REMOVAL-Cancel rows with the FC_REMOVAL rows they withdraw (same invoice, ASIN, qty).

	Pairs inside this file are set on `rows`; partners in other files are returned for on_update.
	Returns (netted pairs, notes, other-file updates).
	"""
	live = [r for r in rows if r.get("status") != "Duplicate"]
	invoices = sorted({cstr(r["document_number"]) for r in live if r.get("document_number")})
	others = []
	for start in range(0, len(invoices), 1000):
		others += frappe.db.sql(
			f"""select i.name, i.parent, i.idx, i.document_type, i.document_number, i.asin, i.quantity,
				i.status, i.dispatch_status, i.delivery_note
			from `tab{ROW}` i join `tab{PARENT}` f on f.name = i.parent
			where i.parenttype = %(parent)s and f.return_from = %(b2c)s and i.document_number in %(invoices)s
				and i.parent != %(current)s and i.status = 'Pending'
			order by i.parent, i.idx for update""",
			{"parent": PARENT, "b2c": B2C, "invoices": invoices[start : start + 1000], "current": doc.name or ""},
			as_dict=True,
		)

	def candidates(row, wanted_type):
		same = [
			r
			for r in live
			if r is not row
			and r.get("document_type") == wanted_type
			and r.get("status") == "Pending"
			and cstr(r.get("document_number")) == cstr(row.get("document_number"))
			and cstr(r.get("asin")) == cstr(row.get("asin"))
			and flt(r.get("quantity"), 3) == flt(row.get("quantity"), 3)
			and not r.get("_paired")
		]
		other = [
			r
			for r in others
			if r.document_type == wanted_type
			and cstr(r.document_number) == cstr(row.get("document_number"))
			and cstr(r.asin) == cstr(row.get("asin"))
			and flt(r.quantity, 3) == flt(row.get("quantity"), 3)
			and not r.get("_paired")
		]
		return same + other

	pairs, notes, other_updates = 0, [], []
	for row in live:
		if row.get("status") != "Pending" or row.get("_paired"):
			continue
		wanted = REMOVAL if row.get("document_type") == CANCEL else CANCEL
		for partner in candidates(row, wanted):
			removal = partner if wanted == REMOVAL else row
			cancel = row if wanted == REMOVAL else partner
			if removal.get("dispatch_status") in DISPATCH_ACTIVE:
				message = _("Amazon cancelled invoice {0} (ASIN {1}) but Delivery Note {2} already exists: cancel or delete it on the Finance site.").format(
					cstr(removal.get("document_number")), cstr(removal.get("asin")), cstr(removal.get("delivery_note")) or "-"
				)
				notes.append(message)
				if cancel is row:
					row["dispatch_message"] = message
				continue
			for r in (row, partner):
				r["_paired"] = True
			own_label = _("{0} {1} in {2}").format(wanted, cstr(partner.get("document_number")), cstr(partner.get("parent") or doc.name))
			row["status"] = "Netted Off"
			row["netted_against"] = own_label[:140]
			back_label = _("{0} {1} in {2}").format(row.get("document_type"), cstr(row.get("document_number")), doc.name)
			if partner in others:
				other_updates.append((partner.name, partner.parent, back_label[:140]))
			else:
				partner["status"] = "Netted Off"
				partner["netted_against"] = back_label[:140]
			pairs += 1
			break
	for r in live:
		r.pop("_paired", None)
	return pairs, notes, other_updates


def apply_other_file_netting(doc, other_updates):
	"""Partner rows in other files (after this file got its name)."""
	from lifelong_integrations.lifelong_integrations.api.ecommerce_return import update_file_summary

	now = now_datetime()
	touched = set()
	for name, parent, label in other_updates:
		frappe.db.set_value(
			ROW, name, {"status": "Netted Off", "netted_against": label, "status_updated_on": now}, update_modified=False
		)
		touched.add(parent)
	update_file_summary(touched)


def release_netting(doc):
	"""Before this file is deleted: rows of other files netted against it become Pending again."""
	from lifelong_integrations.lifelong_integrations.api.ecommerce_return import update_file_summary

	touched = set()
	for row in doc.items:
		if row.status != "Netted Off":
			continue
		partner_type = REMOVAL if row.document_type == CANCEL else CANCEL
		for partner in frappe.get_all(
			ROW,
			filters={
				"parenttype": PARENT,
				"parent": ["!=", doc.name],
				"document_type": partner_type,
				"document_number": row.document_number,
				"asin": row.asin,
				"status": "Netted Off",
				"netted_against": ["like", f"%{doc.name}%"],
			},
			fields=["name", "parent"],
		):
			frappe.db.set_value(
				ROW, partner.name, {"status": "Pending", "netted_against": None, "status_updated_on": now_datetime()}, update_modified=False
			)
			touched.add(partner.parent)
	update_file_summary(touched)


def locked_rows(doc):
	"""Rows that stop the file from being replaced or deleted."""
	return [
		row.idx
		for row in doc.items
		if row.status in ("Draft", "Submitted") or row.dispatch_status in DISPATCH_ACTIVE
	]


# --- Create Delivery Notes ------------------------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def create_delivery_notes(name, include_without_invoice=0):
	"""Queue the Finance Delivery Notes of every removal invoice of this file that has none yet."""
	doc = frappe.get_doc(PARENT, name)
	doc.check_permission("write")
	if doc.return_from != B2C:
		frappe.throw(_("Delivery Notes are created only for Amazon B2C files"))
	settings = frappe.get_cached_doc("Lifelong Settings")
	if not settings.target_site_url:
		frappe.throw(_("Set the Finance site URL and API key in Lifelong Settings"), title=_("Not configured"))

	rows = frappe.db.sql(
		f"""select name, document_number, document_type, status, dispatch_status, supplier_invoice
		from `tab{ROW}` where parenttype=%s and parent=%s order by idx for update""",
		(PARENT, name),
		as_dict=True,
	)
	by_invoice = {}
	for r in rows:
		if r.document_type == REMOVAL and r.status not in ("Duplicate", "Netted Off"):
			by_invoice.setdefault(r.document_number, []).append(r)

	queued, without_invoice, busy = [], [], []
	for invoice, invoice_rows in by_invoice.items():
		# already has a Delivery Note (or one is being made), or is inwarded
		if any(r.dispatch_status in DISPATCH_ACTIVE or r.status != "Pending" for r in invoice_rows):
			busy.append(invoice)
			continue
		if not cint(include_without_invoice) and not any(r.supplier_invoice for r in invoice_rows):
			without_invoice.append(invoice)
			continue
		queued.append(invoice)

	if len(queued) > MAX_INVOICES_PER_RUN:
		queued = queued[:MAX_INVOICES_PER_RUN]
	now = now_datetime()
	for invoice in queued:
		for r in by_invoice[invoice]:
			frappe.db.set_value(
				ROW,
				r.name,
				{"dispatch_status": "Creating", "dispatch_message": None, "dispatch_updated_on": now},
				update_modified=False,
			)
	if queued:
		frappe.enqueue(
			run_create_delivery_notes,
			queue="long",
			timeout=3600,
			enqueue_after_commit=True,
			file_name=name,
			invoices=queued,
			user=frappe.session.user,
			job_id=f"ecrf_b2c_dn::{name}",
			deduplicate=False,
		)
	return {"queued": queued, "without_invoice": without_invoice, "busy": busy}


def run_create_delivery_notes(file_name, invoices, user=None):
	"""Background job: one Finance call per invoice, committed one by one."""
	done = failed = 0
	try:
		for position, invoice in enumerate(invoices, start=1):
			ok = create_one(file_name, invoice)
			frappe.db.commit()
			done += 1 if ok else 0
			failed += 0 if ok else 1
			frappe.publish_realtime(
				"ecrf_b2c_progress",
				{"name": file_name, "current": position, "total": len(invoices), "invoice": invoice},
				user=user,
				doctype=PARENT,
				docname=file_name,
			)
	finally:
		# A crash must never leave rows stuck in Creating
		frappe.db.rollback()
		stuck = frappe.get_all(
			ROW,
			filters={"parenttype": PARENT, "parent": file_name, "dispatch_status": "Creating"},
			pluck="name",
		)
		for row_name in stuck:
			frappe.db.set_value(
				ROW,
				row_name,
				{"dispatch_status": None, "dispatch_message": _("Interrupted; click Create Delivery Notes again.")},
				update_modified=False,
			)
		update_summary(file_name)
		frappe.db.commit()
		frappe.publish_realtime(
			"ecrf_b2c_done",
			{"name": file_name, "created": done, "failed": failed},
			user=user,
			doctype=PARENT,
			docname=file_name,
		)


def create_one(file_name, invoice):
	rows = frappe.get_all(
		ROW,
		filters={
			"parenttype": PARENT,
			"parent": file_name,
			"document_number": invoice,
			"document_type": REMOVAL,
			"dispatch_status": "Creating",
		},
		fields=["*"],
		order_by="idx",
	)
	if not rows:
		return False
	try:
		payload = build_payload(file_name, rows)
		result = call_finance(payload)
		values = {
			"dispatch_status": "Draft",
			"delivery_note": cstr(result.get("delivery_note"))[:140],
			"dispatch_message": cstr(result.get("message"))[:1000] or None,
			"dispatch_updated_on": now_datetime(),
		}
		if result.get("docstatus") == 1:
			values["dispatch_status"] = "Submitted"
		if result.get("sales_invoice"):
			values["sales_invoice"] = cstr(result.get("sales_invoice"))[:140]
		for r in rows:
			frappe.db.set_value(ROW, r.name, values, update_modified=False)
		return True
	except Exception as e:
		frappe.db.rollback()
		message = frappe.utils.strip_html(cstr(e))[:1000] or _("Unknown error")
		if not isinstance(e, frappe.ValidationError):
			frappe.log_error(f"Amazon B2C Delivery Note {invoice}", frappe.get_traceback())
		for r in rows:
			frappe.db.set_value(
				ROW,
				r.name,
				{"dispatch_status": None, "dispatch_message": message, "dispatch_updated_on": now_datetime()},
				update_modified=False,
			)
		return False


HEADER_FIELDS = (
	"document_number",
	"document_date",
	"shipment_id",
	"purchase_order",
	"ship_from_fc",
	"ship_from_city",
	"ship_from_state",
	"ship_from_postal_code",
	"ship_to_city",
	"ship_to_state",
	"ship_to_postal_code",
	"gstin_of_supplier",
	"gstin_of_receiver",
	"irn_number",
	"irn_filing_status",
	"irn_date",
)
LINE_FIELDS = (
	"name",
	"asin",
	"sku",
	"quantity",
	"hsn",
	"taxable_value",
	"total_amount",
	"igst_tax_rate",
	"igst_tax_amount",
	"cgst_tax_rate",
	"cgst_tax_amount",
	"sgst_tax_rate",
	"sgst_tax_amount",
	"utgst_tax_rate",
	"utgst_tax_amount",
	"cess_tax_rate",
	"cess_tax_amount",
)


def build_payload(file_name, rows):
	from lifelong_integrations.lifelong_integrations.api.ecommerce_return import read_supplier_invoice

	first = rows[0]
	header = {f: cstr(first.get(f)) or None for f in HEADER_FIELDS}
	mismatch = [f for f in HEADER_FIELDS if f != "irn_date" and len({cstr(r.get(f)) for r in rows}) > 1]
	if mismatch:
		frappe.throw(
			_("Invoice {0}: rows differ in {1}").format(first.document_number, ", ".join(mismatch)),
			title=_("Inconsistent invoice"),
		)
	header.update(
		{
			"return_file": file_name,
			"lines": [{f: (r.get(f) if f not in ("name", "asin", "sku", "hsn") else cstr(r.get(f))) for f in LINE_FIELDS} for r in rows],
			"supplier_invoice": None,
		}
	)
	with_invoice = next((r for r in rows if r.supplier_invoice), None)
	if with_invoice:
		header["supplier_invoice"] = read_supplier_invoice(with_invoice.name)
	return header


def call_finance(payload, method=FINANCE_METHOD, timeout=180):
	from lifelong_integrations.lifelong_integrations.api.live_site_api import live_site_connection

	base_url, headers = live_site_connection()
	try:
		resp = requests.post(
			f"{base_url}/api/method/{method}",
			json={"payload": payload},
			headers=headers,
			timeout=timeout,
		)
	except requests.RequestException as e:
		frappe.throw(_("Finance site not reachable: {0}").format(e))
	try:
		body = resp.json()
	except ValueError:
		body = {}
	if not resp.ok:
		frappe.throw(_("Finance site: {0}").format(finance_error(body) or resp.text[:500]))
	return body.get("message") or {}


def finance_error(body):
	"""The readable error of a failed Frappe API call."""
	import json

	messages = body.get("_server_messages")
	if messages:
		try:
			parts = [json.loads(m).get("message") for m in json.loads(messages)]
			text = "; ".join(frappe.utils.strip_html(cstr(p)) for p in parts if p)
			if text:
				return text
		except Exception:
			pass
	exc = cstr(body.get("exception"))
	return exc.split(":", 1)[-1].strip()[:500] if exc else None


def update_summary(file_name):
	from lifelong_integrations.lifelong_integrations.api.ecommerce_return import update_file_summary

	update_file_summary({file_name})
