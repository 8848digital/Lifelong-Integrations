# Copyright (c) 2026, 8848 Digital LLP and contributors
# For license information, please see license.txt

"""UniCommerce Get Inventory Snapshot, stored in Unicommerce Inventory Log.

https://documentation.unicommerce.com/docs/inventory-snapshot.html
"""

import frappe
from frappe import _
from frappe.utils import now_datetime

from lifelong_integrations.lifelong_integrations.api.decathlon_api.unicommerce_client import \
    UNICOMMERCE_SETTINGS
from lifelong_integrations.lifelong_integrations.api.unicommerce_api.common import (
    call_unicommerce, connect, create_log, enqueue_once, get_minutes_since,
    save_last_success, start_from_button, start_scheduled_run)

INVENTORY_LOG = "Unicommerce Inventory Log"
INVENTORY_PATH = "/inventory/inventorySnapshot/get"
JOB = "lifelong_integrations.lifelong_integrations.api.unicommerce_api.inventory_sync.sync_inventory"
JOB_ID = "unicommerce_inventory_sync"
# UniCommerce does not accept more than 24 hours
MAX_MINUTES = 1440
# Sent as an error when no SKU changed in the period
NO_CHANGES_ERROR = "INVENTORY_NOT_AVAILABLE"


def inventory_scheduler():
	"""Called every 5 minutes (see hooks.py); starts the sync when it is enabled and due."""
	if start_scheduled_run("inventory_sync"):
		enqueue_once(JOB, JOB_ID)


@frappe.whitelist(methods=["POST"])
def get_inventory():
	"""
	Get Inventory button: start the sync now. Shown only when the API is enabled.

	**Endpoint:** `/api/method/lifelong_integrations.lifelong_integrations.api.unicommerce_api.inventory_sync.get_inventory`
	**HTTP Method:** POST
	**Parameters:** None (reads Lifelong Unicommerce Settings).
	**Response:** a message to show to the user.
	"""
	frappe.has_permission(UNICOMMERCE_SETTINGS, "write", throw=True)
	settings = frappe.get_doc(UNICOMMERCE_SETTINGS)
	if not settings.enable_inventory_sync:
		frappe.throw(_("Tick Enable Inventory Sync API first."))
	if not settings.get_facilities("allow_inventory_sync"):
		frappe.throw(_("Tick Allow Inventory Sync API for at least one facility."))
	return start_from_button(JOB, JOB_ID)


def sync_inventory():
	"""Get the inventory changed since the last success, one call and one log per allowed facility."""
	facilities = frappe.get_doc(UNICOMMERCE_SETTINGS).get_facilities(
		"allow_inventory_sync"
	)
	connection = facilities and connect(INVENTORY_LOG)
	if not connection:
		return

	for row in facilities:
		started_on = now_datetime()
		payload = {
			"updatedSinceInMinutes": get_minutes_since(
				row.inventory_last_success, started_on, MAX_MINUTES
			)
		}
		data, log = call_unicommerce(
			connection, INVENTORY_PATH, payload, row.facility_code, empty_error=NO_CHANGES_ERROR
		)

		if data is None:
			log["title"] = f"{row.facility_code}: could not get inventory"
		else:
			log["sku_count"] = len(data.get("inventorySnapshots") or [])
			log["title"] = f"{row.facility_code}: got inventory of {log['sku_count']} SKU(s)"
			log[
				"message"
			] = f"SKUs updated in the last {payload['updatedSinceInMinutes']} minutes."
		create_log(INVENTORY_LOG, **log)

		if data is not None:
			save_last_success(row, "inventory_last_success", started_on)
