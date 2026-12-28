# Copyright (c) 2026, 8848 Digital LLP and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from lifelong_integrations.lifelong_integrations.doctype.lifelong_integration_settings.lifelong_integration_settings import \
    validate_scheduler_interval

MAX_INTERVAL = 1440
LAST_RUN_FIELDS = (
	"inventory_sync_last_run",
	"sales_invoice_last_run",
	"invoice_status_last_run",
)
LAST_SUCCESS_FIELDS = (
	"inventory_last_success",
	"sales_invoice_last_success",
	"invoice_status_last_success",
)


class LifelongUnicommerceSettings(Document):
	def validate(self):
		"""Clean the site and codes, and check the scheduled APIs."""
		self.clean_site()
		self.clean_codes("facilities", "facility_code")
		self.clean_codes("channels", "channel_code")
		self.validate_interval("inventory_sync", _("Inventory Sync"))
		self.validate_interval("sales_invoice", _("Sales Invoice"))
		self.validate_interval("invoice_status", _("Invoice Status"))
		self.keep_run_times()
		self.warn_if_nothing_to_fetch()

	def clean_site(self):
		"""Strip a pasted "https://" and trailing "/" so the site can be
		used directly in URLs."""
		if self.unicommerce_site:
			site = self.unicommerce_site.strip()
			for prefix in ("https://", "http://"):
				if site.startswith(prefix):
					site = site[len(prefix) :]
			self.unicommerce_site = site.rstrip("/")

	def clean_codes(self, table, fieldname):
		"""Strip spaces and stop the same code from being added twice."""
		seen = set()
		for row in self.get(table):
			code = (row.get(fieldname) or "").strip()
			if code in seen:
				frappe.throw(
					_("Row {0}: {1} {2} is already in the table.").format(
						row.idx, row.meta.get_label(fieldname), frappe.bold(code)
					)
				)
			seen.add(code)
			row.set(fieldname, code)

	def validate_interval(self, prefix, label):
		"""Check the scheduler interval of an API that is enabled."""
		if not cint(self.get(f"enable_{prefix}")):
			return
		interval = cint(self.get(f"{prefix}_interval"))
		label = _("{0}: Scheduler Interval (Minutes)").format(label)
		validate_scheduler_interval(interval, label)
		if interval > MAX_INTERVAL:
			frappe.throw(
				_("{0} cannot be more than {1} (24 hours).").format(label, MAX_INTERVAL),
				title=_("Scheduler Interval"),
			)

	def keep_run_times(self):
		"""The jobs write their run times directly to the database, so a form
		opened before the last run must not put older times back."""
		saved = frappe.db.get_singles_dict(self.doctype)
		for fieldname in LAST_RUN_FIELDS:
			self.set(fieldname, saved.get(fieldname))

		rows = {
			row.name: row
			for row in frappe.get_all(
				"Lifelong Unicommerce Facility",
				filters={"parent": self.name},
				fields=["name", "facility_code", *LAST_SUCCESS_FIELDS],
			)
		}
		for row in self.facilities:
			old = rows.get(row.name)
			same_facility = old and old.facility_code == row.facility_code
			for fieldname in LAST_SUCCESS_FIELDS:
				row.set(fieldname, old[fieldname] if same_facility else None)

	def warn_if_nothing_to_fetch(self):
		"""Say so when an API is enabled but has no facility or channel to fetch."""
		messages = []
		if cint(self.enable_inventory_sync) and not self.get_facilities(
			"allow_inventory_sync"
		):
			messages.append(
				_("Inventory Sync: tick Allow Inventory Sync API for at least one facility.")
			)
		if cint(self.enable_sales_invoice) and not self.get_facilities("allow_sales_invoice"):
			messages.append(
				_("Sales Invoice: tick Allow Sales Invoice API for at least one facility.")
			)
		if cint(self.enable_sales_invoice) and not self.get_channels():
			messages.append(
				_("Sales Invoice: tick Allow All Channels or add at least one channel.")
			)
		if cint(self.enable_invoice_status) and not self.get_facilities(
			"allow_invoice_status"
		):
			messages.append(
				_("Invoice Status: tick Allow Invoice Status API for at least one facility.")
			)
		if cint(self.enable_invoice_status) and not self.get_channels():
			messages.append(
				_("Invoice Status: tick Allow All Channels or add at least one channel.")
			)
		if messages:
			frappe.msgprint(
				messages, title=_("Nothing will be fetched yet"), indicator="orange", as_list=True
			)

	def get_facilities(self, allow_field):
		"""Facility rows ticked for one API."""
		return [row for row in self.facilities if cint(row.get(allow_field))]

	def get_channels(self):
		"""Channel codes to fetch sales invoices and invoice status for; [None] means all channels
		in one search, an empty list means nothing."""
		if cint(self.allow_all_channels):
			return [None]
		return [row.channel_code for row in self.channels]
