# Copyright (c) 2026, Lifelong and contributors
# For license information, please see license.txt

"""E-Commerce Return File: a marketplace (Amazon / Flipkart) return file uploaded on the gateway.

Each file row is stored as-is. The Finance site looks rows up by AWB (Tracking number), inwards
them (GRN for an Invoice, Return Receipt for a Credit Note) and writes the document back onto the
row, see lifelong_integrations.lifelong_integrations.api.ecommerce_return.
"""

import re

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, cstr, flt, get_datetime, getdate

from lifelong_integrations.lifelong_integrations.doctype.e_commerce_return_file import amazon_b2c, flipkart_recall

# lower-cased file header -> (fieldname, fieldtype)
COLUMN_MAP = {
	"return id": ("return_id", "Data"),
	"shipment request id": ("shipment_request_id", "Data"),
	"vendor code": ("vendor_code", "Data"),
	"return date": ("return_date", "Date"),
	"authorization id": ("authorization_id", "Data"),
	"reason": ("reason", "Data"),
	"tracking number": ("tracking_number", "Data"),
	"purchase order": ("purchase_order", "Data"),
	"distributor shipment id": ("distributor_shipment_id", "Data"),
	"warehouse": ("warehouse", "Data"),
	"carton": ("carton", "Data"),
	"carrier": ("carrier", "Data"),
	"shipment status": ("shipment_status", "Data"),
	"expected shipment delivery date": ("expected_shipment_delivery_date", "Date"),
	"asin": ("asin", "Data"),
	"ean": ("ean", "Data"),
	"upc": ("upc", "Data"),
	"product": ("product", "Small Text"),
	"product line": ("product_line", "Data"),
	"quantity": ("quantity", "Float"),
	"cost per unit": ("cost_per_unit", "Currency"),
	"total cost": ("total_cost", "Currency"),
	"currency code": ("currency_code", "Data"),
	"ship to state": ("ship_to_state", "Data"),
	"ship from state": ("ship_from_state", "Data"),
	"system ref no": ("system_ref_no", "Data"),
	"shipment id": ("shipment_id", "Data"),
	"document date": ("document_date", "Date"),
	"document number": ("document_number", "Data"),
	"document type": ("document_type", "Data"),
	"original document date": ("original_document_date", "Date"),
	"original document number": ("original_document_number", "Data"),
	"hsn": ("hsn", "Data"),
	"vendor invoice": ("vendor_invoice", "Data"),
	"vendor invoice date": ("vendor_invoice_date", "Date"),
	"igst tax rate": ("igst_tax_rate", "Float"),
	"igst tax amount": ("igst_tax_amount", "Currency"),
	"cess tax rate": ("cess_tax_rate", "Float"),
	"cess tax amount": ("cess_tax_amount", "Currency"),
	"cgst tax rate": ("cgst_tax_rate", "Float"),
	"cgst tax amount": ("cgst_tax_amount", "Currency"),
	"sgst tax rate": ("sgst_tax_rate", "Float"),
	"sgst tax amount": ("sgst_tax_amount", "Currency"),
	"total amount": ("total_amount", "Currency"),
}

REQUIRED_COLUMNS = ("return id", "tracking number", "asin", "quantity", "document type", "document number")

# Values Excel turned into scientific notation (e.g. 1.21123E+12) can no longer be matched.
SCIENTIFIC = re.compile(r"^\s*-?\d+(\.\d+)?[eE][+-]?\d+\s*$")
# Code columns whose digits Excel destroys in scientific notation: the upload is refused (user, 2026-12-16)
STRICT_ID_FIELDS = ("return_id", "tracking_number", "ean", "upc", "shipment_id")

# Row statuses that hold the Return ID for an inward
INWARD_STATUSES = ("Draft", "Submitted")
LOCKED_STATUSES = ("Draft", "Submitted", "Netted Off")

MAX_ROWS = 5000  # a larger file cannot be deleted: its Deleted Document copy exceeds MariaDB max_allowed_packet (16 MB)

# The only row field a user may change after the import
EDITABLE_ROW_FIELDS = ("supplier_invoice",)
SUPPLIER_INVOICE_TYPES = ("pdf", "jpg", "jpeg", "png")


class ECommerceReturnFile(Document):
	def validate(self):
		if self.return_from == flipkart_recall.FLIPKART:
			if self.flags.pop("replace_older_recall_files", None):
				flipkart_recall.drop_replaced_files(self)
			if (
				self.is_new()
				or self.has_value_changed("return_file")
				or self.has_value_changed("return_from")
				or self.recall_files_changed()
			):
				self.import_rows()
			else:
				self.guard_row_edits()
		elif self.is_new() or self.has_value_changed("return_file") or self.has_value_changed("return_from"):
			self.set("recall_files", [])
			self.import_rows()
		else:
			self.guard_row_edits()
		self.share_supplier_invoice()
		self.validate_supplier_invoices()
		self.set_summary()

	def recall_files_changed(self):
		before = self.get_doc_before_save()
		old = [cstr(r.file) for r in (before.get("recall_files") or [])] if before else []
		return [cstr(r.file) for r in (self.get("recall_files") or [])] != old

	def guard_row_edits(self):
		"""Rows are the marketplace's data plus what the Finance site wrote: only Supplier Invoice is editable."""
		before = self.get_doc_before_save()
		if not before:
			return
		old_rows = {row.name: row for row in before.items}
		if {row.name for row in self.items} != set(old_rows):
			frappe.throw(_("Rows cannot be added or removed; upload the file again instead."))
		checked = [
			df
			for df in frappe.get_meta("E-Commerce Return File Item").fields
			if df.fieldtype not in ("Section Break", "Column Break") and df.fieldname not in EDITABLE_ROW_FIELDS
		]
		for row in self.items:
			old = old_rows[row.name]
			for df in checked:
				if _normalise(row.get(df.fieldname), df.fieldtype) != _normalise(old.get(df.fieldname), df.fieldtype):
					frappe.throw(
						_("Row {0}: {1} cannot be changed here (it may have just been updated by an inward; reload the form).").format(
							row.idx, _(df.label)
						)
					)

	def share_supplier_invoice(self):
		"""A Supplier Invoice attached to one row is used for every row of the same Document Number in this file."""
		before = self.get_doc_before_save()
		old = {row.name: row.supplier_invoice for row in before.items} if before else {}
		changed = [
			row
			for row in self.items
			if row.supplier_invoice and row.supplier_invoice != old.get(row.name) and row.document_number
		]
		for source in changed:
			for row in self.items:
				if (
					row is not source
					and not row.supplier_invoice
					and row.document_number == source.document_number
					and row.status != "Duplicate"
				):
					row.supplier_invoice = source.supplier_invoice

	def validate_supplier_invoices(self):
		before = self.get_doc_before_save()
		old = {row.name: row.supplier_invoice for row in before.items} if before else {}
		checked = {}
		for row in self.items:
			if not row.supplier_invoice:
				continue
			extension = cstr(row.supplier_invoice).split("?")[0].rsplit(".", 1)[-1].lower()
			if extension not in SUPPLIER_INVOICE_TYPES:
				frappe.throw(
					_("Row {0}: Supplier Invoice must be a {1} file").format(
						row.idx, " / ".join(t.upper() for t in SUPPLIER_INVOICE_TYPES)
					)
				)
			if row.supplier_invoice == old.get(row.name):
				continue
			if row.supplier_invoice not in checked:
				checked[row.supplier_invoice] = can_use_supplier_invoice(row.supplier_invoice, self.name)
			if not checked[row.supplier_invoice]:
				frappe.throw(
					_("Row {0}: Supplier Invoice must be a file uploaded to this E-Commerce Return File").format(
						row.idx
					)
				)

	def on_trash(self):
		if self.return_from == flipkart_recall.FLIPKART:
			locked = flipkart_recall.locked_rows(self)
			if locked:
				frappe.throw(
					_("Rows {0} have a Sales Order / Delivery Note or are inwarded on the Finance site; cancel / delete those documents first.").format(
						", ".join(map(str, locked[:20]))
					)
				)
			return
		if self.return_from == amazon_b2c.B2C:
			locked = amazon_b2c.locked_rows(self)
			if locked:
				frappe.throw(
					_("Rows {0} have a Delivery Note or are inwarded on the Finance site; cancel / delete those documents first.").format(
						", ".join(map(str, locked[:20]))
					)
				)
			amazon_b2c.release_netting(self)
			return
		locked = [row.idx for row in self.items if row.status in LOCKED_STATUSES]
		if locked:
			frappe.throw(
				_("Rows {0} are already inwarded on the Finance site; cancel those documents first.").format(
					", ".join(map(str, locked[:20]))
				)
			)

	def import_rows(self):
		before = self.get_doc_before_save()
		# the rows are rebuilt from the files: a Version of thousands of rows exceeds MariaDB's
		# max_allowed_packet (the Import Message records the result instead)
		self.flags.ignore_version = True
		if self.return_from == flipkart_recall.FLIPKART and (not before or before.return_from == flipkart_recall.FLIPKART):
			# rows of recalls with Finance documents are kept by the import itself
			return flipkart_recall.import_file(self)
		if before and before.return_from == flipkart_recall.FLIPKART:
			locked = flipkart_recall.locked_rows(before)
		elif before and before.return_from == amazon_b2c.B2C:
			locked = amazon_b2c.locked_rows(before)
		else:
			locked = [row.idx for row in self.items if row.status in LOCKED_STATUSES]
		if locked:
			frappe.throw(
				_("The file cannot be replaced: rows {0} are already inwarded on the Finance site.").format(
					", ".join(map(str, locked[:20]))
				)
			)
		if not self.return_file:
			frappe.throw(_("Attach the return file"))

		header, data = read_return_file(self.return_file)
		b2c = self.return_from == amazon_b2c.B2C
		strict_fields = amazon_b2c.STRICT_ID_FIELDS if b2c else STRICT_ID_FIELDS
		if b2c:
			fields = map_header(header, amazon_b2c.COLUMN_MAP, amazon_b2c.REQUIRED_COLUMNS)
			type_position = next(p for p, (f, _t) in fields.items() if f == "document_type")
		else:
			fields = map_header(header)
		errors, rows = [], []
		scientific = {}
		skipped = 0
		for line_no, values in enumerate(data, start=2):
			if not any(str(v or "").strip() for v in values):
				continue
			# Amazon B2C: only FC removals are kept, so look at the transaction type first
			if b2c and not amazon_b2c.keep_row(
				{"document_type": values[type_position] if type_position < len(values) else None}
			):
				skipped += 1
				continue
			row = {}
			for position, (fieldname, fieldtype) in fields.items():
				value = values[position] if position < len(values) else None
				try:
					row[fieldname] = parse_value(value, fieldtype)
				except ValueError:
					errors.append(
						_("Row {0}: {1} '{2}' is not a valid {3}").format(
							line_no, fieldname, frappe.utils.escape_html(cstr(value)[:60]), fieldtype
						)
					)
			for fieldname in strict_fields:
				if SCIENTIFIC.match(str(row.get(fieldname) or "")):
					scientific.setdefault(fieldname, []).append((line_no, row.get(fieldname)))
			if b2c:
				amazon_b2c.prepare_row(row)
				errors += amazon_b2c.row_errors(row, line_no)
			elif not row.get("return_id"):
				errors.append(_("Row {0}: Return ID is mandatory").format(line_no))
			rows.append(row)

		meta = frappe.get_meta("E-Commerce Return File Item")
		for fieldname in reversed(strict_fields):
			found = scientific.get(fieldname)
			if not found:
				continue
			lines = ", ".join(str(line_no) for line_no, _value in found[:15]) + (", ..." if len(found) > 15 else "")
			errors.insert(
				0,
				_("{0}: {1} row(s) are in Excel scientific notation (e.g. {2}), so the real digits are lost (rows {3}). Format the column as Text in the source file and export it again.").format(
					frappe.bold(meta.get_label(fieldname)), len(found), frappe.utils.escape_html(cstr(found[0][1])), lines
				),
			)

		if errors:
			frappe.throw("<br>".join(errors[:50]) + ("<br>..." if len(errors) > 50 else ""), title=_("Return file has errors"))
		if not rows:
			if b2c:
				frappe.throw(
					_("The file has no FC_REMOVAL / FC_REMOVAL-Cancel rows ({0} other rows skipped).").format(skipped)
				)
			frappe.throw(_("The return file has no rows"))
		if len(rows) > MAX_ROWS:
			frappe.throw(_("The return file has {0} rows; at most {1} are allowed per file.").format(len(rows), MAX_ROWS))
		if b2c:
			return self.import_b2c_rows(rows, skipped)

		# Return IDs not shipped yet (no Tracking number) come again in a later report with their AWB:
		# then the earlier un-shipped rows are superseded instead of the new rows becoming Duplicate.
		# One import at a time: two files uploaded together must still see each other's Return IDs
		frappe.db.sql("select name from `tabDocType` where name = %s for update", "E-Commerce Return File")
		existing = get_existing_return_ids({row["return_id"] for row in rows}, self.name)
		shipped_now = {row["return_id"] for row in rows if row.get("tracking_number")}
		self.flags.superseded_rows = []
		self.set("items", [])
		duplicates = 0
		for return_id, earlier in existing.items():
			live = [e for e in earlier if e.status != "Duplicate"]
			if live and return_id in shipped_now and all(not e.tracking_number and e.status == "Pending" for e in live):
				self.flags.superseded_rows.extend(live)
				existing[return_id] = []
		for row in rows:
			row["status"] = "Pending"
			earlier = existing.get(row["return_id"])
			if earlier:
				row["status"] = "Duplicate"
				row["duplicate_of"] = ", ".join(sorted({e.parent for e in earlier}))[:140]
				duplicates += 1
			self.append("items", row)

		message = [
			_("{0} rows imported, {1} marked Duplicate (Return ID already present in another file).").format(len(rows), duplicates)
		]
		not_shipped = sum(1 for row in rows if not row.get("tracking_number"))
		if not_shipped:
			message.append(
				_("{0} row(s) have no Tracking number yet (not shipped); they cannot be inwarded until a later file brings their AWB.").format(
					not_shipped
				)
			)
		if self.flags.superseded_rows:
			message.append(
				_("{0} earlier row(s) without a Tracking number were superseded by this file (now Duplicate).").format(
					len(self.flags.superseded_rows)
				)
			)
		self.import_message = "\n".join(message)

	def import_b2c_rows(self, rows, skipped):
		# One import at a time: two files uploaded together must still see each other's rows
		frappe.db.sql("select name from `tabDocType` where name = %s for update", "E-Commerce Return File")
		for row in rows:
			row["status"] = "Pending"
		duplicates = amazon_b2c.mark_duplicates(rows, self.name)
		pairs, notes, other_updates = amazon_b2c.net_off(self, rows)
		self.flags.b2c_netting = other_updates
		self.flags.superseded_rows = []
		self.set("items", [])
		for row in rows:
			self.append("items", row)

		removal_invoices = {
			r["document_number"] for r in rows if r["document_type"] == amazon_b2c.REMOVAL and r["status"] == "Pending"
		}
		open_cancels = sum(1 for r in rows if r["document_type"] == amazon_b2c.CANCEL and r["status"] == "Pending")
		message = [
			_("{0} FC_REMOVAL / FC_REMOVAL-Cancel rows imported ({1} other rows skipped), {2} marked Duplicate (already in another Amazon B2C file).").format(
				len(rows), skipped, duplicates
			),
			_("{0} invoice(s) ready for Delivery Notes.").format(len(removal_invoices)),
		]
		if pairs:
			message.append(_("{0} FC_REMOVAL-Cancel row(s) netted off against their FC_REMOVAL rows.").format(pairs))
		if open_cancels:
			message.append(
				_("{0} FC_REMOVAL-Cancel row(s) have no matching FC_REMOVAL row (its invoice is in a file not uploaded yet, or already has a Delivery Note).").format(
					open_cancels
				)
			)
		message += notes[:10]
		self.import_message = "\n".join(message)

	def on_update(self):
		flipkart_recall.after_import(self)
		other_updates = self.flags.pop("b2c_netting", None)
		if other_updates:
			amazon_b2c.apply_other_file_netting(self, other_updates)
		superseded = self.flags.pop("superseded_rows", None) if self.flags.get("superseded_rows") else None
		if not superseded:
			return
		from lifelong_integrations.lifelong_integrations.api.ecommerce_return import update_file_summary

		for row in superseded:
			frappe.db.set_value(
				"E-Commerce Return File Item",
				row.name,
				{"status": "Duplicate", "duplicate_of": _("Superseded by {0}").format(self.name)[:140]},
				update_modified=False,
			)
		update_file_summary({row.parent for row in superseded})

	def set_summary(self):
		statuses = [row.status for row in self.items]
		self.total_rows = len(statuses)
		self.pending_rows = statuses.count("Pending")
		self.duplicate_rows = statuses.count("Duplicate")
		self.netted_off_rows = statuses.count("Netted Off")
		self.inwarded_rows = sum(statuses.count(s) for s in INWARD_STATUSES)
		self.cancelled_rows = statuses.count("Cancelled")
		self.dispatched_rows = sum(1 for row in self.items if row.delivery_note)


def check_file_access(file_url, docname):
	"""A file read into this E-Commerce Return File must be one uploaded to it (or by this user to the
	unsaved form), so no other private file of the gateway can be read through it."""
	files = frappe.get_all(
		"File",
		filters={"file_url": file_url, "is_folder": 0},
		fields=["name", "attached_to_doctype", "attached_to_name", "owner"],
	)
	for f in files:
		own_upload = f.owner == frappe.session.user and (
			not f.attached_to_name or cstr(f.attached_to_name).startswith("new-")
		)
		attached_here = f.attached_to_doctype == "E-Commerce Return File" and docname and f.attached_to_name == docname
		if (attached_here or own_upload) and frappe.has_permission("File", "read", doc=f.name):
			return f.name
	frappe.throw(
		_("File {0} is not attached to this E-Commerce Return File").format(frappe.utils.escape_html(cstr(file_url).rsplit("/", 1)[-1])),
		exc=frappe.PermissionError,
	)


def can_use_supplier_invoice(file_url, parent):
	"""Only a file uploaded to this E-Commerce Return File (and readable by the user) can be a Supplier Invoice,
	so a row can never point the Finance site at some other private file of the gateway."""
	name = frappe.db.get_value(
		"File",
		{"file_url": file_url, "attached_to_doctype": "E-Commerce Return File", "attached_to_name": parent, "is_folder": 0},
		"name",
	)
	return bool(name) and frappe.has_permission("File", "read", doc=name)


def read_return_file(file_url):
	"""Return (header, rows) of an attached CSV or XLSX file."""
	file_doc = frappe.get_doc("File", {"file_url": file_url})
	extension = (file_doc.file_name or file_url).rsplit(".", 1)[-1].lower()
	content = file_doc.get_content()
	if extension in ("xlsx", "xlsm"):
		from frappe.utils.xlsxutils import read_xlsx_file_from_attached_file

		data = read_xlsx_file_from_attached_file(fcontent=content)
	elif extension == "csv":
		from frappe.utils.csvutils import read_csv_content

		if isinstance(content, str):
			content = content.encode("utf-8")
		data = read_csv_content(content)
	else:
		frappe.throw(_("Upload a .csv or .xlsx file"))
	data = [list(r) for r in data if r is not None]
	if len(data) < 2:
		frappe.throw(_("The return file has no rows"))
	return data[0], data[1:]


def map_header(header, column_map=None, required_columns=None):
	column_map = column_map or COLUMN_MAP
	required_columns = required_columns or REQUIRED_COLUMNS
	fields, seen = {}, set()
	for position, label in enumerate(header):
		key = re.sub(r"\s+", " ", str(label or "").replace("﻿", "")).strip().lower()
		if key in column_map and key not in seen:
			fields[position] = column_map[key]
			seen.add(key)
	missing = [c for c in required_columns if c not in seen]
	if missing:
		frappe.throw(_("Columns missing in the return file: {0}").format(", ".join(m.title() for m in missing)))
	return fields


def parse_value(value, fieldtype):
	if value is None:
		return None
	if isinstance(value, float) and value.is_integer() and fieldtype == "Data":
		value = int(value)
	text = str(value).strip()
	if text == "":
		return None
	if fieldtype == "Datetime":
		return get_datetime(value) if hasattr(value, "year") else get_datetime(text)
	if fieldtype == "Date":
		if hasattr(value, "year"):
			return getdate(value)
		match = re.match(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})$", text)
		if match:
			day, month, year = map(int, match.groups())
			return getdate(f"{year:04d}-{month:02d}-{day:02d}")
		return getdate(text)
	if fieldtype in ("Float", "Currency"):
		return flt(text.replace(",", "")) if re.match(r"^-?[\d,]*\.?\d+$", text.replace(",", "")) else _bad(text)
	if fieldtype == "Int":
		return cint(text)
	return text[:140] if fieldtype == "Data" else text


def _normalise(value, fieldtype):
	if value in (None, ""):
		return None
	if fieldtype == "Date":
		return cstr(getdate(value))
	if fieldtype == "Datetime":
		return cstr(get_datetime(value))
	if fieldtype in ("Float", "Currency", "Int", "Check"):
		return flt(value, 6)
	return cstr(value)


def _bad(text):
	raise ValueError(text)


def get_existing_return_ids(return_ids, current_file):
	"""Return ID -> rows (name, parent, tracking_number, status) of other files that already hold it."""
	found = {}
	ids = list(return_ids)
	for start in range(0, len(ids), 1000):
		for row in frappe.db.sql(
			"""select name, return_id, parent, tracking_number, status
			from `tabE-Commerce Return File Item`
			where parenttype = 'E-Commerce Return File' and return_id in %(ids)s and parent != %(current)s
			for update""",  # locking read: sees rows committed by an import that ran just before
			{"ids": ids[start : start + 1000], "current": current_file or ""},
			as_dict=True,
		):
			found.setdefault(row.return_id, []).append(row)
	return found


# --- Bulk upload of marketplace invoices / credit notes -----------------------------------------

HEADER_PATTERNS = {
	"system_ref_no": re.compile(r"System\s*Ref\s*No\.?\s*:\s*([0-9]{6,})", re.I),
	"document_number": re.compile(r"(?:Invoice|Credit\s*Note|Debit\s*Note)\s*Number\s*:\s*([A-Z0-9][A-Z0-9/\-]{4,})", re.I),
}
SHIPMENT_IDS = re.compile(r"Shipment\s*ID\s*:\s*([0-9,\s]+)", re.I)
MAX_BULK_FILES = 500
PARENT_DOCTYPE = "E-Commerce Return File"


@frappe.whitelist(methods=["POST"])
def map_supplier_invoices(name, file_urls, replace_existing=0):
	"""Match uploaded invoice / credit note files to this file's rows and set their Supplier Invoice.

	A file is matched to ONE marketplace document by, in order: the System Ref No printed in it,
	its Invoice Number, a System Ref No / Document Number in the file name, or a Shipment ID that
	belongs to a single document. Every non-Duplicate row of that document gets the file.
	"""
	doc = frappe.get_doc("E-Commerce Return File", name)
	doc.check_permission("write")
	file_urls = frappe.parse_json(file_urls) if isinstance(file_urls, str) else file_urls
	if not isinstance(file_urls, list) or not file_urls:
		frappe.throw(_("No files to map"))
	if len(file_urls) > MAX_BULK_FILES:
		frappe.throw(_("At most {0} files at a time").format(MAX_BULK_FILES))
	replace_existing = cint(replace_existing)

	rows = [row for row in doc.items if row.status != "Duplicate"]
	index = {"system_ref_no": {}, "document_number": {}, "shipment_id": {}}
	for row in rows:
		for key in index:
			value = cstr(row.get(key)).strip().upper()
			if value:
				index[key].setdefault(value, []).append(row)

	results = []
	for file_url in file_urls:
		expanded, errors = _expand_zip(doc, cstr(file_url))
		results += errors
		for url in expanded:
			results.append(_map_one_file(doc, url, index, replace_existing))
	frappe.db.set_value("E-Commerce Return File", doc.name, "modified", frappe.utils.now(), update_modified=False)
	return results


def _map_one_file(doc, file_url, index, replace_existing):
	file_doc = frappe.db.get_value(
		"File",
		{"file_url": file_url, "attached_to_doctype": "E-Commerce Return File", "attached_to_name": doc.name},
		["name", "file_name", "is_private"],
		as_dict=True,
	)
	result = {"file": file_url.rsplit("/", 1)[-1], "file_url": file_url}
	if not file_doc:
		return dict(result, status="Error", message=_("File is not attached to this E-Commerce Return File"))
	if not file_doc.is_private:
		# Supplier invoices are never public, even if "Set all public" was clicked
		private = frappe.get_doc("File", file_doc.name)
		private.is_private = 1
		private.save(ignore_permissions=True)
		file_url = private.file_url
		result["file_url"] = file_url
	result["file"] = file_doc.file_name or result["file"]
	extension = cstr(file_doc.file_name or file_url).rsplit(".", 1)[-1].lower()
	if extension not in SUPPLIER_INVOICE_TYPES:
		return dict(result, status="Error", message=_("Only PDF / JPG / JPEG / PNG files can be used"))

	text = _pdf_header_text(file_doc.name) if extension == "pdf" else ""
	found = {key: [m.upper() for m in pattern.findall(text)] for key, pattern in HEADER_PATTERNS.items()}
	shipment_ids = []
	for block in SHIPMENT_IDS.findall(text):
		shipment_ids += [s for s in re.sub(r"\s+", "", block).split(",") if len(s) >= 8]
	name_tokens = [t.upper() for t in re.findall(r"[A-Za-z0-9][A-Za-z0-9\-]{5,}", cstr(file_doc.file_name).rsplit(".", 1)[0])]

	attempts = [
		(_("System Ref No in the document"), "system_ref_no", found["system_ref_no"]),
		(_("Invoice Number in the document"), "document_number", found["document_number"]),
		(_("System Ref No in the file name"), "system_ref_no", name_tokens),
		(_("Document Number in the file name"), "document_number", name_tokens),
		(_("Shipment ID"), "shipment_id", shipment_ids + name_tokens),
	]
	matched, ambiguous = None, None
	for label, key, values in attempts:
		for value in values:
			target = index[key].get(value)
			if not target:
				continue
			documents = {(cstr(r.system_ref_no), cstr(r.document_number)) for r in target}
			if len(documents) > 1:
				if key == "shipment_id":
					ambiguous = ambiguous or (value, sorted({d[1] for d in documents}))
					continue  # one shipment carries several documents: not decisive
			matched = (label, value, target)
			break
		if matched:
			break

	read_keys = ", ".join(
		f"{k}: {', '.join(v[:2])}" for k, v in (("System Ref No", found["system_ref_no"]), ("Invoice Number", found["document_number"])) if v
	)
	if not matched and ambiguous:
		return dict(
			result,
			status="Not Matched",
			message=_("Shipment ID {0} has several documents ({1}); name the file by its System Ref No or Invoice Number").format(
				ambiguous[0], ", ".join(ambiguous[1][:5])
			),
		)
	if not matched:
		return dict(
			result,
			status="Not Matched",
			message=_("No row of this file has {0}").format(read_keys or _("the numbers in the file name"))
			if (read_keys or name_tokens)
			else _("No System Ref No / Invoice Number could be read (scanned image?); rename the file to its System Ref No"),
		)

	label, value, target = matched
	# The whole document: every row with the same System Ref No / Document Number
	first = target[0]
	document_rows = [
		r
		for r in doc.items
		if r.status != "Duplicate"
		and (
			(first.system_ref_no and cstr(r.system_ref_no) == cstr(first.system_ref_no))
			or (not first.system_ref_no and cstr(r.document_number) == cstr(first.document_number))
		)
	]
	conflict = [v for v in found["system_ref_no"] if v and first.system_ref_no and v != cstr(first.system_ref_no).upper()]
	if conflict and label != _("System Ref No in the document"):
		return dict(result, status="Error", message=_("File name points to {0} but the document says System Ref No {1}").format(value, conflict[0]))

	updated = kept = 0
	for r in document_rows:
		if r.supplier_invoice and not replace_existing:
			kept += 1
			continue
		frappe.db.set_value("E-Commerce Return File Item", r.name, "supplier_invoice", file_url, update_modified=False)
		r.supplier_invoice = file_url
		updated += 1
	return dict(
		result,
		status="Mapped" if updated else "Already Attached",
		matched_by=label,
		key=value,
		document_number=first.document_number,
		system_ref_no=first.system_ref_no,
		document_type=first.document_type,
		rows_updated=updated,
		rows_kept=kept,
	)


MAX_ZIP_MEMBER_BYTES = 25 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 300 * 1024 * 1024


def _expand_zip(doc, file_url):
	"""A ZIP uploaded to this file becomes one private File per PDF / JPG / PNG inside it.

	Returns (file_urls to map, error results). Anything else is returned unchanged.
	"""
	import io
	import os
	import zipfile

	if not cstr(file_url).split("?")[0].lower().endswith(".zip"):
		return [file_url], []
	name = frappe.db.get_value(
		"File", {"file_url": file_url, "attached_to_doctype": PARENT_DOCTYPE, "attached_to_name": doc.name}, "name"
	)
	result = {"file": file_url.rsplit("/", 1)[-1], "file_url": file_url}
	if not name:
		return [], [dict(result, status="Error", message=_("File is not attached to this E-Commerce Return File"))]
	zip_doc = frappe.get_doc("File", name)
	result["file"] = zip_doc.file_name or result["file"]
	content = zip_doc.get_content()
	if isinstance(content, str):
		content = content.encode("utf-8", "ignore")
	try:
		archive = zipfile.ZipFile(io.BytesIO(content))
	except zipfile.BadZipFile:
		frappe.delete_doc("File", zip_doc.name, ignore_permissions=True)
		return [], [dict(result, status="Error", message=_("Not a valid ZIP file"))]
	urls, errors, total = [], [], 0
	with archive:
		members = [i for i in archive.infolist() if not i.is_dir()]
		if len(members) > MAX_BULK_FILES:
			return [], [dict(result, status="Error", message=_("The ZIP holds more than {0} files").format(MAX_BULK_FILES))]
		for info in members:
			member = os.path.basename(info.filename)
			extension = member.rsplit(".", 1)[-1].lower() if "." in member else ""
			if not member or member.startswith(".") or "__MACOSX" in info.filename:
				continue
			entry = {"file": f"{result['file']} / {member}", "file_url": None}
			if extension not in SUPPLIER_INVOICE_TYPES:
				errors.append(dict(entry, status="Error", message=_("Only PDF / JPG / JPEG / PNG files can be used")))
				continue
			total += info.file_size
			if info.file_size > MAX_ZIP_MEMBER_BYTES or total > MAX_ZIP_TOTAL_BYTES:
				errors.append(dict(entry, status="Error", message=_("File too large (25 MB per file, 300 MB per ZIP)")))
				continue
			content = archive.read(info)
			if len(content) > MAX_ZIP_MEMBER_BYTES:
				errors.append(dict(entry, status="Error", message=_("File too large (25 MB per file, 300 MB per ZIP)")))
				continue
			file_doc = frappe.get_doc(
				{
					"doctype": "File",
					"file_name": member,
					"content": content,
					"is_private": 1,
					"attached_to_doctype": PARENT_DOCTYPE,
					"attached_to_name": doc.name,
				}
			)
			# write permission was checked by the caller; File would otherwise load this document
			# (up to 5,000 rows) twice per invoice: permission check + attachment comment
			file_doc.flags.ignore_permissions = True
			file_doc.create_attachment_record = lambda: None
			file_doc.insert()
			urls.append(file_doc.file_url)
	# The archive itself is not kept: its invoices are now files of their own
	frappe.delete_doc("File", zip_doc.name, ignore_permissions=True)
	if urls:
		doc.add_comment("Attachment", _("{0} invoice file(s) extracted from {1}").format(len(urls), frappe.utils.escape_html(zip_doc.file_name or "")))
	return urls, errors


def _pdf_header_text(file_name):
	"""Text of the first page (the header holds the numbers); empty when unreadable."""
	try:
		import io

		from pypdf import PdfReader

		content = frappe.get_doc("File", file_name).get_content()
		if isinstance(content, str):
			content = content.encode("latin-1", "ignore")
		reader = PdfReader(io.BytesIO(content))
		return reader.pages[0].extract_text() or "" if reader.pages else ""
	except Exception:
		return ""
