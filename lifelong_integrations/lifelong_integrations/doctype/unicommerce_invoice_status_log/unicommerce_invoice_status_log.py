# Copyright (c) 2026, 8848 Digital LLP and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.query_builder import Interval
from frappe.query_builder.functions import Now


class UnicommerceInvoiceStatusLog(Document):
	@staticmethod
	def clear_old_logs(days=90):
		"""Log Settings: logs older than `days` are deleted (hooks default_log_clearing_doctypes)."""
		table = frappe.qb.DocType("Unicommerce Invoice Status Log")
		frappe.db.delete(table, filters=(table.modified < (Now() - Interval(days=days))))
