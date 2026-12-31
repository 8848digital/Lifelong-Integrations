"""Gateway API for E-Commerce Return Files, called by the Finance site's E-Commerce Return.

The Finance site's API user needs the "E-Commerce Return Manager" role (or System Manager).

Flow: get_rows (AWB -> rows of its Return IDs) -> Finance validates and creates draft GRN /
Return Receipt -> claim_rows (writes the documents onto the rows; fails if another E-Commerce
Return already holds the Return ID) -> update_reference_status as the documents are submitted,
cancelled or deleted -> release_rows when the Finance E-Commerce Return is cancelled.
"""

import frappe
from frappe import _
from frappe.utils import cstr, getdate, now_datetime

ROLES = ("System Manager", "E-Commerce Return Manager")
ROW = "E-Commerce Return File Item"
PARENT = "E-Commerce Return File"
RETURN_FROM = ("Amazon", "Amazon B2C", "Flipkart")
B2C = "Amazon B2C"
FLIPKART = "Flipkart"
# looked up by document number (Amazon B2C invoice, Flipkart Recall Id) instead of AWB
BY_DOCUMENT = (B2C, FLIPKART)
DISPATCH_STATUSES = ("Draft", "Submitted", "Cancelled", "Deleted")
REFERENCE_TYPES = ("GRN", "Return Receipt")
CLAIM_STATUSES = ("Draft", "Submitted", "Netted Off")
REFERENCE_STATUSES = ("Draft", "Submitted", "Cancelled")
INWARD_FIELDS = (
	"reference_type",
	"reference_name",
	"finance_reference",
	"item_code",
	"material_state",
	"inward_warehouse",
	"inward_date",
	"netted_against",
)
ROW_FIELDS = [
	"name",
	"parent",
	"return_id",
	"tracking_number",
	"asin",
	# Finance matches the entered item by EAN (2026-12-31)
	"ean",
	"product",
	"quantity",
	"cost_per_unit",
	"total_cost",
	"document_type",
	"document_number",
	"document_date",
	"system_ref_no",
	"original_document_number",
	"original_document_date",
	"vendor_code",
	"vendor_invoice",
	"vendor_invoice_date",
	"warehouse",
	"distributor_shipment_id",
	"ship_from_state",
	"ship_to_state",
	"hsn",
	"igst_tax_rate",
	"cgst_tax_rate",
	"sgst_tax_rate",
	"cess_tax_rate",
	"total_amount",
	"purchase_order",
	"return_date",
	"reason",
	"status",
	"reference_type",
	"reference_name",
	"finance_reference",
	"supplier_invoice",
	# Amazon B2C (FC removals)
	"shipment_id",
	"ship_from_fc",
	"gstin_of_supplier",
	"gstin_of_receiver",
	"ship_to_postal_code",
	"taxable_value",
	"dispatch_status",
	"delivery_note",
	"sales_invoice",
	"netted_against",
	# Flipkart recalls
	"sku",
	"fsn",
	"sales_order",
	"recall_status",
	"destination_address",
]
MAX_AWBS = 500
MAX_ATTACHMENT_BYTES = 15 * 1024 * 1024


def check_access():
	frappe.only_for(ROLES)


def _list(value, name, limit=MAX_AWBS):
	value = frappe.parse_json(value) if isinstance(value, str) else value
	if not isinstance(value, list) or not value:
		frappe.throw(_("{0} must be a non-empty list").format(name))
	if len(value) > limit:
		frappe.throw(_("At most {0} {1} per call").format(limit, name))
	return value


def _text(value, name, required=True):
	value = cstr(value).strip()
	if required and not value:
		frappe.throw(_("{0} is required").format(name))
	if len(value) > 140:
		frappe.throw(_("{0} is too long").format(name))
	return value


@frappe.whitelist(methods=["POST"])
def get_rows(return_from, awb_numbers=None, invoice_numbers=None):
	"""Rows (Duplicate rows left out) of every Return ID that the given AWBs belong to.

	Returns {"rows": [...], "unknown_awbs": [...]}. Amazon B2C is looked up by Invoice Number
	instead, Flipkart by Recall Id (invoice_numbers): {"rows": [...], "unknown_invoices": [...]}.
	"""
	check_access()
	return_from = _text(return_from, "Return From")
	if return_from not in RETURN_FROM:
		frappe.throw(_("Return From must be one of {0}").format(", ".join(RETURN_FROM)))
	# Flipkart by AWB (an older Finance site) still gets the AWB answer: no Flipkart row has an AWB now
	if return_from == B2C or (return_from in BY_DOCUMENT and awb_numbers is None):
		return _get_b2c_rows(invoice_numbers, return_from)
	awbs = sorted({_text(a, "AWB No") for a in _list(awb_numbers, "AWB numbers")})

	item, parent = frappe.qb.DocType(ROW), frappe.qb.DocType(PARENT)
	return_ids = (
		frappe.qb.from_(item)
		.join(parent)
		.on(parent.name == item.parent)
		.select(item.return_id, item.tracking_number)
		.where(item.parenttype == PARENT)
		.where(item.tracking_number.isin(awbs))
		.where(item.status != "Duplicate")
		.where(parent.return_from == return_from)
		.distinct()
		.run(as_dict=True)
	)
	found = {r.tracking_number for r in return_ids}
	rows = []
	if return_ids:
		rows = (
			frappe.qb.from_(item)
			.join(parent)
			.on(parent.name == item.parent)
			.select(*[item[f] for f in ROW_FIELDS])
			.where(item.parenttype == PARENT)
			.where(item.return_id.isin(sorted({r.return_id for r in return_ids})))
			.where(item.status != "Duplicate")
			.where(parent.return_from == return_from)
			.orderby(item.parent)
			.orderby(item.idx)
			.run(as_dict=True)
		)
	return {"rows": rows, "unknown_awbs": [a for a in awbs if a not in found]}


def _get_b2c_rows(invoice_numbers, return_from=B2C):
	invoices = sorted({_text(i, "Invoice Number") for i in _list(invoice_numbers, "Invoice numbers")})
	if return_from == FLIPKART:
		invoices = sorted({i.upper() for i in invoices})
	item, parent = frappe.qb.DocType(ROW), frappe.qb.DocType(PARENT)
	rows = (
		frappe.qb.from_(item)
		.join(parent)
		.on(parent.name == item.parent)
		.select(*[item[f] for f in ROW_FIELDS])
		.where(item.parenttype == PARENT)
		.where(item.return_id.isin(invoices))
		.where(item.status != "Duplicate")
		.where(parent.return_from == return_from)
		.orderby(item.parent)
		.orderby(item.idx)
		.run(as_dict=True)
	)
	found = {r.return_id for r in rows}
	return {"rows": rows, "unknown_invoices": [i for i in invoices if i not in found]}


@frappe.whitelist(methods=["POST"])
def get_supplier_invoice(row_name):
	"""The Supplier Invoice file attached to a row: {"file_name", "content" (base64)}."""
	check_access()
	return read_supplier_invoice(_text(row_name, "Row"))


def read_supplier_invoice(row_name):
	import base64

	file_url = frappe.db.get_value(ROW, {"name": row_name, "parenttype": PARENT}, "supplier_invoice")
	if not file_url:
		frappe.throw(_("Row {0} has no Supplier Invoice").format(row_name))
	parent = frappe.db.get_value(ROW, row_name, "parent")
	# only a file uploaded to the row's own E-Commerce Return File is served
	file_name = frappe.db.get_value(
		"File",
		{"file_url": file_url, "attached_to_doctype": PARENT, "attached_to_name": parent, "is_folder": 0},
		"name",
	)
	if not file_name:
		frappe.throw(_("The Supplier Invoice file of row {0} is missing").format(row_name))
	file_doc = frappe.get_doc("File", file_name)
	content = file_doc.get_content()
	if isinstance(content, str):
		content = content.encode("utf-8")
	if len(content) > MAX_ATTACHMENT_BYTES:
		frappe.throw(_("Supplier Invoice of row {0} is larger than 15 MB").format(row_name))
	return {"file_name": file_doc.file_name, "content": base64.b64encode(content).decode()}


@frappe.whitelist(methods=["POST"])
def claim_rows(finance_reference, return_ids, updates):
	"""Write the Finance documents onto the rows of the given Return IDs, atomically.

	Fails when any row of those Return IDs is already Draft / Submitted for another
	E-Commerce Return, so one Return ID is inwarded once.
	"""
	check_access()
	finance_reference = _text(finance_reference, "Finance Reference")
	return_ids = sorted({_text(r, "Return ID") for r in _list(return_ids, "Return IDs")})
	updates = _list(updates, "updates", limit=20000)

	rows = frappe.db.sql(
		f"""select name, parent, return_id, status, finance_reference, reference_name
		from `tab{ROW}` where parenttype=%s and return_id in %s and status != 'Duplicate'
		order by name for update""",
		(PARENT, return_ids),
		as_dict=True,
	)
	by_name = {r.name: r for r in rows}
	taken = [
		r
		for r in rows
		if r.status in ("Draft", "Submitted") and r.finance_reference and r.finance_reference != finance_reference
	]
	if taken:
		frappe.throw(
			"<br>".join(
				_("Return ID {0} is already inwarded in {1} ({2}, {3})").format(
					r.return_id, r.finance_reference, r.reference_name or "-", r.status
				)
				for r in taken[:20]
			),
			title=_("Return ID already inwarded"),
		)

	now = now_datetime()
	touched = set()
	for update in updates:
		name = cstr(update.get("name"))
		row = by_name.get(name)
		if not row:
			frappe.throw(_("Row {0} does not belong to Return IDs {1}").format(name, ", ".join(return_ids)))
		status = update.get("status")
		if status not in CLAIM_STATUSES:
			frappe.throw(_("Invalid status {0}").format(status))
		if status != "Netted Off" and update.get("reference_type") not in REFERENCE_TYPES:
			frappe.throw(_("Invalid reference type {0}").format(update.get("reference_type")))
		values = {f: (cstr(update.get(f))[:140] or None) for f in INWARD_FIELDS}
		values["finance_reference"] = finance_reference
		values["inward_date"] = getdate(update.get("inward_date")) if update.get("inward_date") else None
		values.update({"status": status, "status_updated_on": now})
		frappe.db.set_value(ROW, name, values, update_modified=False)
		touched.add(row.parent)
	update_file_summary(touched)
	return {"updated": len(updates)}


@frappe.whitelist(methods=["POST"])
def update_reference_status(finance_reference, reference_type, reference_name, status):
	"""A Finance GRN / Return Receipt was submitted, cancelled or deleted."""
	check_access()
	finance_reference = _text(finance_reference, "Finance Reference")
	reference_type = _text(reference_type, "Reference Type")
	reference_name = _text(reference_name, "Reference Name")
	if reference_type not in REFERENCE_TYPES or status not in REFERENCE_STATUSES:
		frappe.throw(_("Invalid reference type or status"))

	rows = frappe.get_all(
		ROW,
		filters={
			"parenttype": PARENT,
			"finance_reference": finance_reference,
			"reference_type": reference_type,
			"reference_name": reference_name,
		},
		fields=["name", "parent", "return_id"],
	)
	now = now_datetime()
	touched = {r.parent for r in rows}
	for r in rows:
		frappe.db.set_value(ROW, r.name, {"status": status, "status_updated_on": now}, update_modified=False)

	if status == "Cancelled":
		# Netted-off rows are freed once nothing of the Return ID is inwarded by this reference any more
		for return_id in {r.return_id for r in rows}:
			siblings = frappe.get_all(
				ROW,
				filters={"parenttype": PARENT, "finance_reference": finance_reference, "return_id": return_id},
				fields=["name", "parent", "status"],
			)
			if not any(s.status in ("Draft", "Submitted") for s in siblings):
				for s in siblings:
					if s.status == "Netted Off":
						frappe.db.set_value(
							ROW, s.name, {"status": "Cancelled", "status_updated_on": now}, update_modified=False
						)
						touched.add(s.parent)
	update_file_summary(touched)
	return {"updated": len(rows)}


@frappe.whitelist(methods=["POST"])
def release_rows(finance_reference):
	"""The Finance E-Commerce Return was cancelled: its rows become Pending again."""
	check_access()
	finance_reference = _text(finance_reference, "Finance Reference")
	rows = frappe.get_all(
		ROW,
		filters={"parenttype": PARENT, "finance_reference": finance_reference},
		fields=["name", "parent", "status"],
	)
	if any(r.status == "Submitted" for r in rows):
		frappe.throw(_("Some documents of {0} are submitted; cancel them first").format(finance_reference))
	values = {f: None for f in INWARD_FIELDS}
	values.update({"status": "Pending", "status_updated_on": now_datetime()})
	for r in rows:
		frappe.db.set_value(ROW, r.name, values, update_modified=False)
	update_file_summary({r.parent for r in rows})
	return {"released": len(rows)}


def update_file_summary(files):
	for name in files:
		counts = dict(
			frappe.db.sql(
				f"select status, count(*) from `tab{ROW}` where parenttype=%s and parent=%s group by status",
				(PARENT, name),
			)
		)
		frappe.db.set_value(
			PARENT,
			name,
			{
				"total_rows": sum(counts.values()),
				"pending_rows": counts.get("Pending", 0),
				"duplicate_rows": counts.get("Duplicate", 0),
				"netted_off_rows": counts.get("Netted Off", 0),
				"inwarded_rows": counts.get("Draft", 0) + counts.get("Submitted", 0),
				"cancelled_rows": counts.get("Cancelled", 0),
				"dispatched_rows": frappe.db.count(
					ROW, {"parenttype": PARENT, "parent": name, "delivery_note": ["is", "set"]}
				),
			},
			update_modified=False,
		)


@frappe.whitelist(methods=["POST"])
def update_dispatch_status(delivery_note, status, sales_invoice=None, message=None):
	"""Amazon B2C / Flipkart recall: a Finance Delivery Note was submitted / cancelled / deleted, or got its
	Sales Invoice.

	Deleted (or a draft DN removed) frees the rows: Create Delivery Notes can make a new one.
	"""
	check_access()
	delivery_note = _text(delivery_note, "Delivery Note")
	if status not in DISPATCH_STATUSES:
		frappe.throw(_("Invalid status {0}").format(status))
	sales_invoice = _text(sales_invoice, "Sales Invoice", required=False) or None
	rows = frappe.db.sql(
		f"""select name, parent, sales_invoice from `tab{ROW}`
		where parenttype=%s and delivery_note=%s order by name for update""",
		(PARENT, delivery_note),
		as_dict=True,
	)
	now = now_datetime()
	for r in rows:
		if status == "Deleted":
			values = {
				"dispatch_status": None,
				"delivery_note": None,
				"sales_invoice": None,
				"dispatch_message": _("Delivery Note {0} was deleted on the Finance site.").format(delivery_note),
			}
		else:
			values = {"dispatch_status": status}
			if sales_invoice:
				values["sales_invoice"] = sales_invoice
			if message is not None:
				values["dispatch_message"] = cstr(message)[:1000] or None
		values["dispatch_updated_on"] = now
		frappe.db.set_value(ROW, r.name, values, update_modified=False)
	update_file_summary({r.parent for r in rows})
	return {"updated": len(rows)}
