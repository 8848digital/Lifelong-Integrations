# Copyright (c) 2026, Lifelong and contributors
# For license information, please see license.txt

"""Flipkart recalls: the Recall Visibility Report joined with the recall item-wise files.

- Return File = the Recall Visibility Report (one line per recall); Recall Item-wise Files = one file
  per recall (Flipkart names it after the recall number: 5846414.xlsx is Recall Id SP_5846414; a
  "Recall Id" column in the file wins). Upload Recall Item Files takes several files or a ZIP.
- On save the rows are rebuilt: one row per item line of a recall (report columns + item columns),
  CANCELLED recalls are left out, a recall without its item-wise file gets one header row (nothing to
  dispatch until the file is attached). Rows of a recall that already has a Sales Order / Delivery Note
  or is inwarded are kept as they are.
- Return ID = Recall Id. A recall present in another Flipkart file: Duplicate when that file already
  made its Sales Order / Delivery Note (or inwarded it); otherwise the earlier rows are superseded
  (reports are cumulative: the latest report has the latest status).
- After the save the recalls ready for dispatch (item rows with a quantity) are sent to the Finance
  site, which creates the internal Sales Order + draft Delivery Note (Sales Invoice on DN submit); the
  button "Create Sales Orders / Delivery Notes" retries the ones that failed.
"""

import io
import json
import os
import re
import zipfile

import frappe
from frappe import _
from frappe.utils import cstr, flt, getdate, now_datetime

from lifelong_integrations.lifelong_integrations.doctype.e_commerce_return_file import amazon_b2c

FLIPKART = "Flipkart"
RECALL = "Recall"
ROW = "E-Commerce Return File Item"
PARENT = "E-Commerce Return File"
FINANCE_METHOD = "lifelong_automation.lifelong_automation.doctype.e_commerce_return.flipkart_recall.create_recall_documents"
DISPATCH_ACTIVE = amazon_b2c.DISPATCH_ACTIVE
INWARDED = ("Draft", "Submitted", "Netted Off")
MAX_RECALLS_PER_RUN = 500
MAX_ITEM_FILES = 500
ITEM_FILE_TYPES = ("xlsx", "xlsm", "csv")
MAX_ZIP_MEMBER_BYTES = 25 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 300 * 1024 * 1024
BLANK = {"", "N/A", "NA", "-", "NONE", "NULL"}
RECALL_ID = re.compile(r"^[A-Z0-9][A-Z0-9_\-]{2,59}$")  # as the Finance site checks it

# Recall Visibility Report header (lower case) -> (fieldname, fieldtype)
REPORT_MAP = {
	"recall id": ("return_id", "Data"),
	"seller id": ("vendor_code", "Data"),
	"current status": ("recall_status", "Data"),
	"warehouse id": ("warehouse", "Data"),
	"recall type": ("recall_type", "Data"),
	"created by": ("recall_created_by", "Data"),
	"recall creation date": ("recall_creation_date", "Datetime"),
	"destination address": ("destination_address", "Small Text"),
	"wh dispatched at": ("wh_dispatched_at", "Datetime"),
	"completed at": ("completed_at", "Datetime"),
	"requested units": ("requested_units", "Float"),
	"warehouse confirmed units": ("confirmed_units", "Float"),
	"packed qty": ("packed_qty", "Float"),
	"transfer type": ("transfer_type", "Data"),
	"is srr": ("is_srr", "Data"),
	"reject reason": ("reject_reason", "Data"),
	"remark": ("recall_remark", "Data"),
}
REPORT_REQUIRED = ("recall id", "current status", "warehouse id", "destination address")

# Recall item-wise file header (lower case) -> (fieldname, fieldtype)
ITEM_MAP = {
	"recall id": ("return_id", "Data"),
	"product name": ("product", "Small Text"),
	"fsn": ("fsn", "Data"),
	"listing id": ("listing_id", "Data"),
	"sku id": ("sku", "Data"),
	"brand": ("brand", "Data"),
	"requested quantity": ("requested_quantity", "Float"),
	"dispatched quantity": ("dispatched_quantity", "Float"),
	"delivered quantity": ("delivered_quantity", "Float"),
	"wsn": ("wsn", "Data"),
	"order id": ("flipkart_order_id", "Data"),
	"return id": ("flipkart_return_id", "Data"),
	"investigation reason": ("investigation_reason", "Data"),
	"return reason": ("return_reason", "Data"),
}
ITEM_REQUIRED = ("sku id",)
# SKU-level columns: Flipkart merges them over the unit (WSN) rows of the SKU
SKU_FIELDS = ("product", "fsn", "listing_id", "sku", "brand", "requested_quantity", "dispatched_quantity", "delivered_quantity")


def clean(value):
	"""Flipkart writes N/A for empty cells."""
	return None if value is None or cstr(value).strip().upper() in BLANK else value


def recall_digits(value):
	return re.sub(r"\D", "", cstr(value))


def original_name(file_name, content_hash=None):
	"""The name the file was uploaded with: Frappe appends the content hash's last 6 characters
	(5846414.xlsx -> 58464149b33ad.xlsx) when a file of that name is already on disk."""
	file_name = cstr(file_name)
	stem, dot, extension = file_name.rpartition(".")
	if not dot:
		stem, extension = file_name, ""
	suffix = cstr(content_hash)[-6:]
	if suffix and len(stem) > len(suffix) and stem.endswith(suffix):
		stem = stem[: -len(suffix)]
	return f"{stem}.{extension}" if dot else stem


def match_digits_prefix(stem, digit_keys):
	"""Recall number at the start of a digit run with at most a 6-character random suffix after it."""
	for run in re.findall(r"\d{5,}", stem):
		hits = [d for d in digit_keys if run.startswith(d) and len(run) - len(d) <= 6]
		if len(hits) == 1:
			return hits[0]
	return None


def is_locked(row):
	"""A row whose recall already has Finance documents (or is inwarded) is never rebuilt."""
	# a cancelled / deleted Delivery Note frees the recall: the Finance site makes a new one from the
	# same Sales Order
	return bool(row.get("dispatch_status") in DISPATCH_ACTIVE or row.get("status") in ("Draft", "Submitted"))


def locked_rows(doc):
	return [row.idx for row in doc.items if is_locked(row)]


# --- import --------------------------------------------------------------------------------------------


def import_file(doc):
	"""Rebuild doc.items from the report + item-wise files (called from validate)."""
	from lifelong_integrations.lifelong_integrations.doctype.e_commerce_return_file.e_commerce_return_file import (
		MAX_ROWS,
		SCIENTIFIC,
		check_file_access,
		map_header,
		parse_value,
		read_return_file,
	)

	if not doc.return_file:
		frappe.throw(_("Attach the Recall Visibility Report"))
	check_file_access(doc.return_file, doc.name)
	header, data = read_return_file(doc.return_file)
	fields = map_header(header, REPORT_MAP, REPORT_REQUIRED)

	errors, recalls, cancelled, repeated = [], {}, [], []
	for line_no, values in enumerate(data, start=2):
		if not any(cstr(v).strip() for v in values):
			continue
		row = {}
		for position, (fieldname, fieldtype) in fields.items():
			value = clean(values[position] if position < len(values) else None)
			try:
				row[fieldname] = parse_value(value, fieldtype)
			except ValueError:
				errors.append(
					_("Report row {0}: {1} '{2}' is not a valid {3}").format(
						line_no, fieldname, frappe.utils.escape_html(cstr(value)[:60]), fieldtype
					)
				)
		recall = cstr(row.get("return_id")).strip().upper()
		if not recall:
			errors.append(_("Report row {0}: Recall Id is mandatory").format(line_no))
			continue
		if SCIENTIFIC.match(recall):
			errors.append(_("Report row {0}: Recall Id {1} is in Excel scientific notation").format(line_no, frappe.utils.escape_html(recall)))
			continue
		if not RECALL_ID.match(recall):
			errors.append(_("Report row {0}: Recall Id '{1}' is not valid").format(line_no, frappe.utils.escape_html(recall[:60])))
			continue
		row["return_id"] = recall
		row["recall_status"] = cstr(row.get("recall_status")).strip().upper() or None
		if row["recall_status"] == "CANCELLED":
			cancelled.append(recall)
			continue
		for fieldname, label in (("warehouse", _("Warehouse Id")), ("destination_address", _("Destination Address"))):
			if not row.get(fieldname):
				errors.append(_("Report row {0} (recall {1}): {2} is mandatory").format(line_no, frappe.utils.escape_html(recall), label))
		if recall in recalls:
			repeated.append(recall)
			continue
		recalls[recall] = row
	if errors:
		frappe.throw("<br>".join(errors[:50]) + ("<br>..." if len(errors) > 50 else ""), title=_("Recall Visibility Report has errors"))
	if not recalls:
		frappe.throw(_("The Recall Visibility Report has no recalls other than CANCELLED ones ({0}).").format(len(cancelled)))

	by_digits = {}
	for recall in recalls:
		by_digits.setdefault(recall_digits(recall), []).append(recall)
	cancelled_set = set(cancelled)
	cancelled_digits = {recall_digits(c): c for c in cancelled}

	# item-wise files
	items_by_recall, file_of_recall, zero_lines = {}, {}, 0
	for file_row in doc.get("recall_files") or []:
		file_row.recall_id = None
		file_row.item_rows = 0
		file_row.join_message = None
		try:
			check_file_access(file_row.file, doc.name)
			lines, file_recall = read_item_file(file_row.file, map_header, parse_value)
		except Exception as e:
			frappe.clear_last_message()
			file_row.join_status = "Error"
			file_row.join_message = frappe.utils.strip_html(cstr(e))[:500]
			continue
		# the uploaded name: identical files share one stored file_url (Frappe keeps one copy per content)
		if not file_row.get("file_name") and doc.name:
			names = {
				original_name(f.file_name, f.content_hash)
				for f in frappe.get_all(
					"File",
					filters={"file_url": file_row.file, "attached_to_doctype": PARENT, "attached_to_name": doc.name},
					fields=["file_name", "content_hash"],
				)
			}
			if len(names) == 1:
				file_row.file_name = cstr(next(iter(names)))[:140]
		file_name = cstr(file_row.get("file_name")) or cstr(file_row.file).rsplit("/", 1)[-1]
		candidates = [file_recall] if file_recall else []
		if not candidates:
			candidates = [d for d in re.findall(r"\d{5,}", file_name.rsplit(".", 1)[0])]
		recall, cancelled_recall = None, None
		for candidate in candidates:
			key = candidate.upper()
			if key in recalls:
				recall = key
			elif key in cancelled_set:
				cancelled_recall = key
			elif len(by_digits.get(recall_digits(key), [])) == 1:
				recall = by_digits[recall_digits(key)][0]
			elif recall_digits(key) in cancelled_digits:
				cancelled_recall = cancelled_digits[recall_digits(key)]
			if recall:
				break
		if not recall and not cancelled_recall and not file_recall:
			# a random suffix Frappe added to a duplicate name (5846414 -> 5846414093be1)
			stem = file_name.rsplit(".", 1)[0]
			digits = match_digits_prefix(stem, [d for d, found in by_digits.items() if len(found) == 1])
			if digits:
				recall = by_digits[digits][0]
			else:
				digits = match_digits_prefix(stem, list(cancelled_digits))
				cancelled_recall = cancelled_digits.get(digits) if digits else None
		if not recall:
			file_row.recall_id = cancelled_recall or (candidates[0] if candidates else None)
			file_row.join_status = "Cancelled Recall" if cancelled_recall else "Not in Report"
			file_row.join_message = (
				_("Recall {0} is CANCELLED in the report.").format(cancelled_recall)
				if cancelled_recall
				else _("No recall of the report matches {0} (name the file after the recall number, e.g. 5846414.xlsx, or add a Recall Id column).").format(
					candidates[0] if candidates else file_name
				)
			)
			continue
		file_row.recall_id = recall
		if recall in file_of_recall:
			file_row.join_status = "Error"
			file_row.join_message = _("Recall {0} already has the item-wise file {1}; remove one of them.").format(recall, file_of_recall[recall])
			continue
		kept = [line for line in lines if flt(line["quantity"]) > 0]
		zero_lines += len(lines) - len(kept)
		unit_notes = [line["unit_note"] for line in lines if line.get("unit_note")]
		file_of_recall[recall] = file_name
		items_by_recall[recall] = [dict(line, recall_file=file_name[:140]) for line in kept]
		file_row.item_rows = len(kept)
		file_row.join_status = "Joined"
		if len(kept) != len(lines):
			file_row.join_message = _("{0} line(s) with no dispatched quantity left out.").format(len(lines) - len(kept))
		if unit_notes:
			file_row.join_message = (cstr(file_row.join_message) + " " + "; ".join(unit_notes[:5])).strip()
		requested = flt(recalls[recall].get("requested_units"))
		# once per SKU block (the unit rows repeat the SKU's quantity)
		file_qty = sum(flt(line.get("requested_quantity") or line["quantity"]) for line in lines if line.get("sku_block"))
		if requested and abs(requested - file_qty) > 0.001:
			file_row.join_message = (cstr(file_row.join_message) + " " + _("Report requests {0} units, the file {1}.").format(requested, file_qty)).strip()

	# rows of recalls that already have Finance documents stay as they are
	before = doc.get_doc_before_save()
	kept_rows, kept_recalls, old_invoices = [], set(), {}
	if before:
		old_rows = [r.as_dict(no_default_fields=True) for r in before.items]
		locked = {r["return_id"] for r in old_rows if is_locked(r)}
		for r in old_rows:
			if r.get("supplier_invoice"):
				old_invoices[(r.get("return_id"), r.get("sku"))] = r["supplier_invoice"]
			if r["return_id"] in locked:
				kept_rows.append(r)
		kept_recalls = locked

	rows, header_only, notes = [], 0, []
	for recall, header in recalls.items():
		if recall in kept_recalls:
			continue
		base = dict(header, document_number=recall, document_type=RECALL, status="Pending")
		lines = items_by_recall.get(recall)
		if lines:
			for line in lines:
				row = dict(base, **{k: v for k, v in line.items() if k not in ("return_id", "sku_block", "unit_note")})
				row["asin"] = row.get("fsn")
				row["supplier_invoice"] = old_invoices.get((recall, row.get("sku")))
				rows.append(row)
		else:
			header_only += 1
			rows.append(dict(base, dispatch_message=_("Attach the recall item-wise file of {0}.").format(recall)))
	for recall in kept_recalls:
		if recall not in recalls:
			notes.append(
				_("Recall {0} already has Finance documents but is not in this report (or is CANCELLED now): its rows are kept.").format(recall)
			)
	if len(rows) + len(kept_rows) > MAX_ROWS:
		frappe.throw(_("The file would have {0} rows; at most {1} are allowed.").format(len(rows) + len(kept_rows), MAX_ROWS))

	# One import at a time: two files uploaded together must still see each other's recalls
	frappe.db.sql("select name from `tabDocType` where name = %s for update", PARENT)
	duplicates, superseded = mark_cross_file(doc, rows)
	doc.flags.superseded_rows = superseded
	doc.flags.flipkart_imported = True

	doc.set("items", [])
	for r in kept_rows:
		doc.append("items", r)
	for r in rows:
		doc.append("items", r)

	ready = ready_recalls(doc)
	joined = sum(1 for r in recalls if r in items_by_recall)
	message = [
		_("{0} recall(s) imported ({1} CANCELLED left out), {2} joined with their item-wise file, {3} still without it.").format(
			len(recalls), len(cancelled), joined, header_only
		),
		_("{0} row(s); {1} marked Duplicate (recall already dispatched or inwarded from another file).").format(
			len(doc.items), duplicates
		),
	]
	if superseded:
		message.append(_("{0} earlier row(s) of these recalls in other files were superseded (now Duplicate).").format(len(superseded)))
	if zero_lines:
		message.append(_("{0} item line(s) with no dispatched quantity left out.").format(zero_lines))
	if repeated:
		message.append(_("Recall(s) listed twice in the report, first line used: {0}").format(", ".join(sorted(set(repeated))[:20])))
	not_joined = [f for f in doc.get("recall_files") or [] if f.join_status != "Joined"]
	if not_joined:
		message.append(_("{0} item-wise file(s) not joined; see Recall Item-wise Files.").format(len(not_joined)))
	for c in cancelled:
		active = frappe.db.sql(
			f"""select i.parent, i.delivery_note from `tab{ROW}` i join `tab{PARENT}` f on f.name = i.parent
			where i.parenttype = %s and f.return_from = %s and i.return_id = %s and i.parent != %s
				and ifnull(i.delivery_note, '') != '' limit 1""",
			(PARENT, FLIPKART, c, doc.name or ""),
			as_dict=True,
		)
		if active:
			notes.append(
				_("Flipkart CANCELLED recall {0}, but Delivery Note {1} exists (file {2}): cancel or delete it on the Finance site.").format(
					c, active[0].delivery_note, active[0].parent
				)
			)
	if ready:
		if frappe.get_cached_doc("Lifelong Settings").get("target_site_url"):
			message.append(_("{0} recall(s) are sent to the Finance site for Sales Order + Delivery Note.").format(len(ready)))
		else:
			message.append(_("{0} recall(s) are ready, but the Finance site is not set in Lifelong Settings.").format(len(ready)))
	message += notes[:20]
	doc.import_message = "\n".join(message)


def read_item_file(file_url, map_header, parse_value):
	"""(lines, recall id from a Recall Id column or None) of one recall item-wise file."""
	from lifelong_integrations.lifelong_integrations.doctype.e_commerce_return_file.e_commerce_return_file import (
		read_return_file,
	)

	header, data = read_return_file(file_url)
	fields = map_header(header, ITEM_MAP, ITEM_REQUIRED)
	if not any(f in ("dispatched_quantity", "requested_quantity") for f, _t in fields.values()):
		frappe.throw(_("Columns missing in the recall item-wise file: Dispatched Quantity / Requested Quantity"))
	lines, recall_ids, groups = [], set(), []
	for line_no, values in enumerate(data, start=2):
		if not any(cstr(v).strip() for v in values):
			continue
		line = {}
		for position, (fieldname, fieldtype) in fields.items():
			value = clean(values[position] if position < len(values) else None)
			try:
				line[fieldname] = parse_value(value, fieldtype)
			except ValueError:
				frappe.throw(
					_("Line {0}: {1} '{2}' is not a valid {3}").format(line_no, fieldname, frappe.utils.escape_html(cstr(value)[:60]), fieldtype)
				)
		unit = cstr(line.get("wsn")).strip()
		previous = lines[-1] if lines else None
		if not line.get("sku") and not line.get("fsn"):
			# Flipkart merges the SKU cells over the unit (WSN) rows of that SKU
			if not previous or not (unit or line.get("flipkart_order_id")):
				frappe.throw(_("Line {0}: SKU Id is mandatory").format(line_no))
			for fieldname in SKU_FIELDS:
				line[fieldname] = previous.get(fieldname)
			groups[-1].append(line)
		elif (
			previous
			and unit
			and cstr(previous.get("wsn")).strip()
			and unit not in {cstr(x.get("wsn")).strip() for x in groups[-1]}
			and cstr(line.get("sku")) == cstr(previous.get("sku"))
			and cstr(line.get("fsn")) == cstr(previous.get("fsn"))
			and line.get("requested_quantity") == previous.get("requested_quantity")
			and line.get("dispatched_quantity") == previous.get("dispatched_quantity")
		):
			# the same SKU block written out per unit, its quantity repeated on every row
			groups[-1].append(line)
		else:
			groups.append([line])
		if line.get("return_id"):
			recall_id = cstr(line["return_id"]).strip().upper()
			if not RECALL_ID.match(recall_id):
				frappe.throw(_("Line {0}: Recall Id '{1}' is not valid").format(line_no, frappe.utils.escape_html(recall_id[:60])))
			recall_ids.add(recall_id)
		lines.append(line)
	if not lines:
		frappe.throw(_("The file has no item lines"))
	for group in groups:
		allocate_units(group)
	if len(recall_ids) > 1:
		frappe.throw(_("The file holds several recalls ({0}); one file per recall.").format(", ".join(sorted(recall_ids)[:5])))
	return lines, (next(iter(recall_ids)) if recall_ids else None)


def allocate_units(group):
	"""A SKU's quantity over its unit (WSN) rows: one each when they match, else spread in whole units."""
	first = group[0]
	dispatched = first.get("dispatched_quantity")
	total = flt(dispatched if dispatched is not None else first.get("requested_quantity"))
	first["sku_block"] = len(group)
	if len(group) == 1:
		first["quantity"] = total
		return
	if total != int(total):
		for i, line in enumerate(group):
			line["quantity"] = total if i == 0 else 0
		return
	base, extra = divmod(int(total), len(group))
	for i, line in enumerate(group):
		line["quantity"] = float(base + (1 if i < extra else 0))
	if len(group) != total:
		first["unit_note"] = _("SKU {0}: {1} WSN row(s) for quantity {2}").format(first.get("sku") or first.get("fsn"), len(group), fmt(total))


def fmt(value):
	return cstr(int(value)) if flt(value) == int(flt(value)) else cstr(value)


def mark_cross_file(doc, rows):
	"""Duplicate when another Flipkart file already dispatched / inwarded the recall; else supersede it."""
	recalls = sorted({r["return_id"] for r in rows})
	earlier = {}
	for start in range(0, len(recalls), 1000):
		for r in frappe.db.sql(
			f"""select i.name, i.parent, i.return_id, i.status, i.dispatch_status, i.sales_order, i.delivery_note
			from `tab{ROW}` i join `tab{PARENT}` f on f.name = i.parent
			where i.parenttype = %(parent)s and f.return_from = %(fk)s and i.return_id in %(recalls)s
				and i.parent != %(current)s and i.status != 'Duplicate'
			for update""",
			{"parent": PARENT, "fk": FLIPKART, "recalls": recalls[start : start + 1000], "current": doc.name or ""},
			as_dict=True,
		):
			earlier.setdefault(r.return_id, []).append(r)
	duplicates, superseded = 0, []
	for recall, others in earlier.items():
		if any(is_locked(o) or o.status in INWARDED for o in others):
			files = ", ".join(sorted({o.parent for o in others}))[:140]
			for r in rows:
				if r["return_id"] == recall:
					r["status"] = "Duplicate"
					r["duplicate_of"] = files
					r["dispatch_message"] = None
					duplicates += 1
		else:
			superseded += others
	return duplicates, superseded


def ready_recalls(doc):
	"""Recalls whose rows can go to the Finance site now."""
	by_recall = {}
	for r in doc.items:
		if r.status == "Duplicate":
			continue
		by_recall.setdefault(r.return_id, []).append(r)
	ready = []
	for recall, rows in by_recall.items():
		if any(is_locked(r) or r.status != "Pending" for r in rows):
			continue
		if all((r.sku or r.fsn) and flt(r.quantity) > 0 for r in rows):
			ready.append(recall)
	return ready


# --- upload of item-wise files (several at once / ZIP) --------------------------------------------------


@frappe.whitelist(methods=["POST"])
def add_recall_item_files(name, files=None, file_urls=None):
	"""Add uploaded recall item-wise files (a ZIP is unpacked) to the file and rebuild its rows.

	files: File names (as the uploader returns them; preferred, they keep the uploaded file name),
	file_urls: their URLs. A file for a recall that already has one replaces it. Returns the Recall
	Item-wise Files table.
	"""
	doc = frappe.get_doc(PARENT, name)
	doc.check_permission("write")
	if doc.return_from != FLIPKART:
		frappe.throw(_("Recall item-wise files belong to Flipkart files"))
	refs = []
	for key, value in (("name", files), ("file_url", file_urls)):
		if isinstance(value, str):
			try:
				value = json.loads(value)
			except ValueError:
				frappe.throw(_("A list of files is expected"))
		if value is None:
			continue
		if not isinstance(value, list):
			frappe.throw(_("A list of files is expected"))
		refs += [(key, cstr(v)) for v in value]
	if not refs:
		frappe.throw(_("No files to add"))
	if len(refs) > MAX_ITEM_FILES:
		frappe.throw(_("At most {0} files at a time").format(MAX_ITEM_FILES))

	errors, added = [], []
	for key, value in refs:
		file_doc = frappe.db.get_value(
			"File",
			{key: value, "attached_to_doctype": PARENT, "attached_to_name": doc.name, "is_folder": 0},
			["name", "file_url", "file_name", "content_hash"],
			as_dict=True,
		)
		if not file_doc:
			errors.append({"file": value.rsplit("/", 1)[-1], "message": _("File is not attached to this E-Commerce Return File")})
			continue
		label = original_name(file_doc.file_name or file_doc.file_url.rsplit("/", 1)[-1], file_doc.content_hash)
		if label.lower().endswith(".zip") or file_doc.file_url.split("?")[0].lower().endswith(".zip"):
			expanded, zip_errors = expand_zip(doc, file_doc.name)
			added += expanded
			errors += zip_errors
			continue
		extension = label.rsplit(".", 1)[-1].lower() if "." in label else ""
		if extension not in ITEM_FILE_TYPES:
			errors.append({"file": label, "message": _("Only XLSX / CSV files (or a ZIP of them)")})
			continue
		added.append((file_doc.file_url, label))
	if len(added) + len(doc.recall_files or []) > MAX_ITEM_FILES * 4:
		frappe.throw(_("Too many recall item-wise files on one E-Commerce Return File"))
	present = {(cstr(r.file), cstr(r.get("file_name"))) for r in doc.recall_files or []}
	for url, label in added:
		if (url, label) not in present:
			doc.append("recall_files", {"file": url, "file_name": label[:140]})
	# a newer file of the same recall replaces the older one: keep the last file per file name stem
	doc.flags.replace_older_recall_files = True
	doc.save()
	return {
		"errors": errors,
		"files": [
			{"file": r.get("file_name") or cstr(r.file).rsplit("/", 1)[-1], "recall_id": r.recall_id, "item_rows": r.item_rows, "status": r.join_status, "message": r.join_message}
			for r in doc.recall_files
		],
		"import_message": doc.import_message,
	}


def drop_replaced_files(doc):
	"""Before the import: of several files that resolve to the same recall, keep the newest row."""
	seen, keep = {}, []
	for row in reversed(doc.get("recall_files") or []):
		stem = (cstr(row.get("file_name")) or cstr(row.file).rsplit("/", 1)[-1]).rsplit(".", 1)[0]
		digits = re.findall(r"\d{5,}", stem)
		key = digits[0] if digits else stem
		if key in seen:
			continue
		seen[key] = row
		keep.append(row)
	if len(keep) != len(doc.recall_files or []):
		doc.set("recall_files", list(reversed(keep)))


def expand_zip(doc, file_name):
	"""Every XLSX / CSV inside the ZIP becomes a private File of this E-Commerce Return File.

	Returns ([(file_url, file name)], errors)."""
	zip_doc = frappe.get_doc("File", file_name)
	label = zip_doc.file_name or file_name
	content = zip_doc.get_content()
	if isinstance(content, str):
		content = content.encode("utf-8", "ignore")
	try:
		archive = zipfile.ZipFile(io.BytesIO(content))
	except zipfile.BadZipFile:
		frappe.delete_doc("File", zip_doc.name, ignore_permissions=True)
		return [], [{"file": label, "message": _("Not a valid ZIP file")}]
	urls, errors, total = [], [], 0
	with archive:
		members = [i for i in archive.infolist() if not i.is_dir()]
		if len(members) > MAX_ITEM_FILES:
			return [], [{"file": label, "message": _("The ZIP holds more than {0} files").format(MAX_ITEM_FILES)}]
		for info in members:
			member = os.path.basename(info.filename)
			if not member or member.startswith(".") or "__MACOSX" in info.filename:
				continue
			extension = member.rsplit(".", 1)[-1].lower() if "." in member else ""
			if extension not in ITEM_FILE_TYPES:
				errors.append({"file": f"{label} / {member}", "message": _("Only XLSX / CSV files")})
				continue
			total += info.file_size
			if info.file_size > MAX_ZIP_MEMBER_BYTES or total > MAX_ZIP_TOTAL_BYTES:
				errors.append({"file": f"{label} / {member}", "message": _("File too large (25 MB per file, 300 MB per ZIP)")})
				continue
			data = archive.read(info)
			if len(data) > MAX_ZIP_MEMBER_BYTES:
				errors.append({"file": f"{label} / {member}", "message": _("File too large (25 MB per file, 300 MB per ZIP)")})
				continue
			file_doc = frappe.get_doc(
				{
					"doctype": "File",
					"file_name": member,
					"content": data,
					"is_private": 1,
					"attached_to_doctype": PARENT,
					"attached_to_name": doc.name,
				}
			)
			# write permission on the E-Commerce Return File was checked by the caller; File would
			# otherwise load that document (thousands of rows) twice per file: permission + comment
			file_doc.flags.ignore_permissions = True
			file_doc.create_attachment_record = lambda: None
			file_doc.insert()
			urls.append((file_doc.file_url, member))
	frappe.delete_doc("File", zip_doc.name, ignore_permissions=True)
	if urls:
		doc.add_comment(
			"Attachment",
			_("{0} recall item-wise file(s) extracted from {1}").format(len(urls), frappe.utils.escape_html(label)),
		)
	return urls, errors


# --- Finance: internal Sales Order + Delivery Note --------------------------------------------------------


def after_import(doc):
	"""on_update: send the ready recalls to the Finance site (in the background)."""
	if not doc.flags.pop("flipkart_imported", None):
		return
	if not frappe.get_cached_doc("Lifelong Settings").get("target_site_url"):
		return
	ready = ready_recalls(doc)
	if ready:
		queue(doc.name, ready)


@frappe.whitelist(methods=["POST"])
def create_documents(name):
	"""Button: send every recall of this file that has no Sales Order / Delivery Note yet."""
	doc = frappe.get_doc(PARENT, name)
	doc.check_permission("write")
	if doc.return_from != FLIPKART:
		frappe.throw(_("Sales Orders are created only for Flipkart files"))
	if not frappe.get_cached_doc("Lifelong Settings").get("target_site_url"):
		frappe.throw(_("Set the Finance site URL and API key in Lifelong Settings"), title=_("Not configured"))
	ready = ready_recalls(doc)
	busy = sorted({r.return_id for r in doc.items if r.status != "Duplicate"} - set(ready))
	queued = queue(name, ready)
	return {"queued": queued, "not_ready": busy}


def queue(file_name, recalls):
	rows = frappe.db.sql(
		f"""select name, return_id, status, dispatch_status, sales_order, delivery_note
		from `tab{ROW}` where parenttype=%s and parent=%s and return_id in %s and status != 'Duplicate'
		order by idx for update""",
		(PARENT, file_name, recalls or [""]),
		as_dict=True,
	)
	by_recall = {}
	for r in rows:
		by_recall.setdefault(r.return_id, []).append(r)
	# re-checked under the row locks: a parallel click must not queue a recall twice
	queued = [recall for recall in recalls if by_recall.get(recall) and not any(is_locked(r) for r in by_recall[recall])]
	queued = queued[:MAX_RECALLS_PER_RUN]
	now = now_datetime()
	for recall in queued:
		for r in by_recall[recall]:
			frappe.db.set_value(
				ROW, r.name, {"dispatch_status": "Creating", "dispatch_message": None, "dispatch_updated_on": now}, update_modified=False
			)
	if queued:
		frappe.enqueue(
			run_create_documents,
			queue="long",
			timeout=3600,
			enqueue_after_commit=True,
			file_name=file_name,
			recalls=queued,
			user=frappe.session.user,
			job_id=f"ecrf_fk_recall::{file_name}::{frappe.generate_hash(length=6)}",
			deduplicate=False,
		)
	return queued


def run_create_documents(file_name, recalls, user=None):
	"""Background job: one Finance call per recall, committed one by one."""
	done = failed = 0
	try:
		for position, recall in enumerate(recalls, start=1):
			ok = create_one(file_name, recall)
			frappe.db.commit()
			done += 1 if ok else 0
			failed += 0 if ok else 1
			frappe.publish_realtime(
				"ecrf_fk_progress",
				{"name": file_name, "current": position, "total": len(recalls), "recall": recall},
				user=user,
				doctype=PARENT,
				docname=file_name,
			)
	finally:
		frappe.db.rollback()
		for row_name in frappe.get_all(
			ROW, filters={"parenttype": PARENT, "parent": file_name, "dispatch_status": "Creating", "return_id": ["in", recalls]}, pluck="name"
		):
			frappe.db.set_value(
				ROW,
				row_name,
				{"dispatch_status": None, "dispatch_message": _("Interrupted; click Create Sales Orders / Delivery Notes again.")},
				update_modified=False,
			)
		amazon_b2c.update_summary(file_name)
		frappe.db.commit()
		frappe.publish_realtime(
			"ecrf_fk_done", {"name": file_name, "created": done, "failed": failed}, user=user, doctype=PARENT, docname=file_name
		)


LINE_FIELDS = ("name", "fsn", "sku", "quantity", "product")


def build_payload(file_name, rows):
	first = rows[0]
	posting = first.wh_dispatched_at or None
	return {
		"recall_id": first.return_id,
		"warehouse_id": cstr(first.warehouse),
		"destination_address": cstr(first.destination_address),
		"transfer_type": cstr(first.transfer_type) or None,
		"recall_type": cstr(first.recall_type) or None,
		"recall_status": cstr(first.recall_status) or None,
		"posting_date": cstr(getdate(posting)) if posting else None,
		"return_file": file_name,
		"sales_order": cstr(first.sales_order) or None,
		"lines": payload_lines(rows),
	}


def payload_lines(rows):
	"""One line per SKU / FSN: the unit (WSN) rows of a SKU are summed."""
	lines = {}
	for r in rows:
		key = (cstr(r.get("sku")).strip().upper(), cstr(r.get("fsn")).strip().upper())
		if key in lines:
			lines[key]["quantity"] = flt(lines[key]["quantity"] + flt(r.get("quantity")), 6)
		else:
			lines[key] = {f: (flt(r.get(f)) if f == "quantity" else cstr(r.get(f))) for f in LINE_FIELDS}
	return list(lines.values())


def create_one(file_name, recall):
	rows = frappe.get_all(
		ROW,
		filters={"parenttype": PARENT, "parent": file_name, "return_id": recall, "dispatch_status": "Creating"},
		fields=["*"],
		order_by="idx",
	)
	if not rows:
		return False
	try:
		# a 500-line recall takes 1-2 minutes on the Finance site (one SO + DN, valuation per line)
		result = amazon_b2c.call_finance(build_payload(file_name, rows), FINANCE_METHOD, timeout=600)
		values = {
			"dispatch_status": "Submitted" if result.get("docstatus") == 1 else "Draft",
			"sales_order": cstr(result.get("sales_order"))[:140] or None,
			"delivery_note": cstr(result.get("delivery_note"))[:140] or None,
			"dispatch_message": cstr(result.get("message"))[:1000] or None,
			"dispatch_updated_on": now_datetime(),
		}
		if not values["delivery_note"]:
			frappe.throw(_("The Finance site returned no Delivery Note"))
		if result.get("sales_invoice"):
			values["sales_invoice"] = cstr(result.get("sales_invoice"))[:140]
		for r in rows:
			frappe.db.set_value(ROW, r.name, values, update_modified=False)
		return True
	except Exception as e:
		frappe.db.rollback()
		message = frappe.utils.strip_html(cstr(e))[:1000] or _("Unknown error")
		if not isinstance(e, frappe.ValidationError):
			frappe.log_error(f"Flipkart recall Sales Order {recall}", frappe.get_traceback())
		for r in rows:
			frappe.db.set_value(
				ROW, r.name, {"dispatch_status": None, "dispatch_message": message, "dispatch_updated_on": now_datetime()}, update_modified=False
			)
		return False
