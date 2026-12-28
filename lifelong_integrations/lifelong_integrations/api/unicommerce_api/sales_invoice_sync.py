# Copyright (c) 2026, 8848 Digital LLP and contributors
# For license information, please see license.txt

"""UniCommerce sales invoices, stored in Unicommerce Sales Invoice Log.

Get Invoice Details works only with a shipping package code, so the codes come
from Search Shipping Package first.

https://documentation.unicommerce.com/docs/shippingpackage-search.html
https://documentation.unicommerce.com/docs/invoice-getdetails.html
"""

import frappe
from frappe import _
from frappe.utils import now_datetime

from lifelong_integrations.lifelong_integrations.api.decathlon_api.unicommerce_client import \
    UNICOMMERCE_SETTINGS
from lifelong_integrations.lifelong_integrations.api.unicommerce_api.common import (
    SEARCH_MAX_MINUTES, call_unicommerce, connect, create_log, enqueue_once,
    get_minutes_since, save_last_success, search_packages, start_from_button,
    start_scheduled_run)

INVOICE_LOG = "Unicommerce Sales Invoice Log"
LOG_SEARCH = "Search Shipping Package"
LOG_INVOICE = "Get Invoice Details"
INVOICE_PATH = "/invoice/details/get"
JOB = "lifelong_integrations.lifelong_integrations.api.unicommerce_api.sales_invoice_sync.sync_sales_invoices"
JOB_ID = "unicommerce_sales_invoice_sync"
# Packages get an invoice when they are packed
INVOICED_STATUSES = [
	"PACKED",
	"READY_TO_SHIP",
	"MANIFESTED",
	"DISPATCHED",
	"SHIPPED",
	"DELIVERED",
]


def sales_invoice_scheduler():
	"""Called every 5 minutes (see hooks.py); starts the sync when it is enabled and due."""
	if start_scheduled_run("sales_invoice"):
		enqueue_once(JOB, JOB_ID)


@frappe.whitelist(methods=["POST"])
def get_sales_invoices():
	"""
	Get Sales Invoices button: start the sync now. Shown only when the API is enabled.

	**Endpoint:** `/api/method/lifelong_integrations.lifelong_integrations.api.unicommerce_api.sales_invoice_sync.get_sales_invoices`
	**HTTP Method:** POST
	**Parameters:** None (reads Lifelong Unicommerce Settings).
	**Response:** a message to show to the user.
	"""
	frappe.has_permission(UNICOMMERCE_SETTINGS, "write", throw=True)
	settings = frappe.get_doc(UNICOMMERCE_SETTINGS)
	if not settings.enable_sales_invoice:
		frappe.throw(_("Tick Enable Sales Invoice API first."))
	if not settings.get_facilities("allow_sales_invoice"):
		frappe.throw(_("Tick Allow Sales Invoice API for at least one facility."))
	if not settings.get_channels():
		frappe.throw(_("Tick Allow All Channels or add at least one channel in Channels."))
	return start_from_button(JOB, JOB_ID)


def sync_sales_invoices():
	"""Get new invoices for every allowed facility, for all channels or the listed ones."""
	settings = frappe.get_doc(UNICOMMERCE_SETTINGS)
	facilities = settings.get_facilities("allow_sales_invoice")
	channels = settings.get_channels()
	connection = facilities and channels and connect(INVOICE_LOG)
	if not connection:
		return

	for row in facilities:
		started_on = now_datetime()
		minutes = get_minutes_since(
			row.sales_invoice_last_success, started_on, SEARCH_MAX_MINUTES
		)
		# a list, so that one failing channel does not stop the others
		results = [
			sync_channel(connection, row.facility_code, channel, minutes) for channel in channels
		]
		if all(results):
			save_last_success(row, "sales_invoice_last_success", started_on)


def sync_channel(connection, facility_code, channel, minutes):
	"""
	Get the invoices of packages updated in the last `minutes` for one
	facility and channel (None for all channels). Invoices already in the log are not fetched again.

	Returns:
	        bool: True if the search and every invoice succeeded.
	"""
	packages, success = search_packages(
		connection,
		facility_code,
		channel,
		minutes,
		INVOICE_LOG,
		statuses=INVOICED_STATUSES,
		log_type=LOG_SEARCH,
	)

	for package in packages:
		if not package.get("invoiceCode") or is_invoice_fetched(facility_code, package):
			continue
		if not fetch_invoice(
			connection, facility_code, package.get("channel") or channel, package
		):
			success = False

	return success


def is_invoice_fetched(facility_code, package):
	"""Whether this package's invoice is already in the log."""
	return bool(
		frappe.db.exists(
			INVOICE_LOG,
			{
				"shipping_package_code": package["code"],
				"invoice_code": package["invoiceCode"],
				"facility_code": facility_code,
				"log_type": LOG_INVOICE,
				"status": "Success",
			},
		)
	)


def fetch_invoice(connection, facility_code, channel, package):
	"""
	Get the invoice of one shipping package and log it.

	Returns:
	        bool: True if UniCommerce returned the invoice.
	"""
	payload = {"shippingPackageCode": package["code"], "return": False}
	data, log = call_unicommerce(connection, INVOICE_PATH, payload, facility_code)
	invoice_code = package["invoiceCode"]
	log.update(
		log_type=LOG_INVOICE,
		channel=channel,
		shipping_package_code=package["code"],
		invoice_code=invoice_code,
		title=f"{invoice_code}: invoice fetched"
		if data
		else f"{invoice_code}: could not get invoice",
	)
	create_log(INVOICE_LOG, **log)
	return data is not None
