# Copyright (c) 2026, 8848 Digital LLP and contributors
# For license information, please see license.txt

"""UniCommerce invoice status, stored in Unicommerce Invoice Status Log.

UniCommerce has no invoice status API. The status is the one of the shipping
package the invoice belongs to, which Search Shipping Package returns together
with the invoice code.

https://documentation.unicommerce.com/docs/shippingpackage-search.html
"""

import frappe
from frappe import _
from frappe.utils import now_datetime

from lifelong_integrations.lifelong_integrations.api.decathlon_api.unicommerce_client import \
    UNICOMMERCE_SETTINGS
from lifelong_integrations.lifelong_integrations.api.unicommerce_api.common import (
    SEARCH_MAX_MINUTES, connect, enqueue_once, get_minutes_since,
    save_last_success, search_packages, start_from_button, start_scheduled_run)

STATUS_LOG = "Unicommerce Invoice Status Log"
JOB = "lifelong_integrations.lifelong_integrations.api.unicommerce_api.invoice_status_sync.sync_invoice_status"
JOB_ID = "unicommerce_invoice_status_sync"


def invoice_status_scheduler():
	"""Called every 5 minutes (see hooks.py); starts the sync when it is enabled and due."""
	if start_scheduled_run("invoice_status"):
		enqueue_once(JOB, JOB_ID)


@frappe.whitelist(methods=["POST"])
def get_invoice_status():
	"""
	Get Invoice Status button: start the sync now. Shown only when the API is enabled.

	**Endpoint:** `/api/method/lifelong_integrations.lifelong_integrations.api.unicommerce_api.invoice_status_sync.get_invoice_status`
	**HTTP Method:** POST
	**Parameters:** None (reads Lifelong Unicommerce Settings).
	**Response:** a message to show to the user.
	"""
	frappe.has_permission(UNICOMMERCE_SETTINGS, "write", throw=True)
	settings = frappe.get_doc(UNICOMMERCE_SETTINGS)
	if not settings.enable_invoice_status:
		frappe.throw(_("Tick Enable Invoice Status API first."))
	if not settings.get_facilities("allow_invoice_status"):
		frappe.throw(_("Tick Allow Invoice Status API for at least one facility."))
	if not settings.get_channels():
		frappe.throw(_("Tick Allow All Channels or add at least one channel in Channels."))
	return start_from_button(JOB, JOB_ID)


def sync_invoice_status():
	"""Get the packages, in any status, that changed since each allowed facility's last success."""
	settings = frappe.get_doc(UNICOMMERCE_SETTINGS)
	facilities = settings.get_facilities("allow_invoice_status")
	channels = settings.get_channels()
	connection = facilities and channels and connect(STATUS_LOG)
	if not connection:
		return

	for row in facilities:
		started_on = now_datetime()
		minutes = get_minutes_since(
			row.invoice_status_last_success, started_on, SEARCH_MAX_MINUTES
		)
		# a list, so that one failing channel does not stop the others
		results = [
			search_packages(connection, row.facility_code, channel, minutes, STATUS_LOG)[1]
			for channel in channels
		]
		if all(results):
			save_last_success(row, "invoice_status_last_success", started_on)
