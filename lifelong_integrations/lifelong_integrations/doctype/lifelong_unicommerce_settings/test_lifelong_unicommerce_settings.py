# Copyright (c) 2026, 8848 Digital LLP and Contributors
# See license.txt

from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, now_datetime

from lifelong_integrations.lifelong_integrations.api.decathlon_api import \
    unicommerce_client as client
from lifelong_integrations.lifelong_integrations.api.unicommerce_api import (
    common, inventory_sync, invoice_status_sync, sales_invoice_sync)

SETTINGS = "Lifelong Unicommerce Settings"
INVENTORY_LOG = "Unicommerce Inventory Log"
INVOICE_LOG = "Unicommerce Sales Invoice Log"
STATUS_LOG = "Unicommerce Invoice Status Log"


def reply(data, status=200):
	"""A fake HTTP response."""
	response = MagicMock(ok=status < 400, status_code=status, text=str(data))
	response.json.return_value = data
	return response


class FakeUnicommerce:
	"""Answers like UniCommerce and remembers every request."""

	def __init__(self):
		self.calls = []
		self.down = set()
		self.packages = [
			{"code": "SP1", "invoiceCode": "INV1", "channel": "AMAZON", "status": "PACKED"},
			{"code": "SP2", "invoiceCode": None, "channel": "AMAZON", "status": "CANCELLED"},
		]

	def post(self, url, headers, json, timeout):
		"""Stand-in for requests.post."""
		path = url.split("/services/rest/v1")[1]
		self.calls.append((path, headers["Facility"], json))
		if (path, headers["Facility"]) in self.down:
			return reply({"successful": False, "errors": [{"description": "Facility is down"}]})
		if path == inventory_sync.INVENTORY_PATH:
			return reply(
				{"successful": True, "inventorySnapshots": [{"itemTypeSKU": "A", "inventory": 5}]}
			)
		if path == common.SEARCH_PATH:
			options = json["searchOptions"]
			start = options["displayStart"]
			page = self.packages[start : start + options["displayLength"]]
			return reply(
				{"successful": True, "totalRecords": len(self.packages), "elements": page}
			)
		return reply(
			{
				"successful": True,
				"invoice": {"code": "INV", "shippingPackageCode": json["shippingPackageCode"]},
			}
		)

	def to(self, path):
		"""Requests sent to one API."""
		return [call for call in self.calls if call[0] == path]


class TestLifelongUnicommerceSettings(FrappeTestCase):
	def setUp(self):
		"""Two facilities: MAIN is allowed for all APIs, OTHER for none."""
		frappe.db.delete("Singles", {"doctype": SETTINGS})
		for doctype in (
			"Lifelong Unicommerce Facility",
			"Lifelong Unicommerce Channel",
			INVENTORY_LOG,
			INVOICE_LOG,
			STATUS_LOG,
		):
			frappe.db.delete(doctype)
		self.settings = frappe.get_doc(SETTINGS)
		self.settings.update(
			{
				"unicommerce_site": "example.test",
				"client_id": "client",
				"facility_code": "ORDERS",
				"username": "user",
				"password": "secret",
				"enable_inventory_sync": 1,
				"inventory_sync_interval": 60,
				"enable_sales_invoice": 1,
				"sales_invoice_interval": 30,
				"enable_invoice_status": 1,
				"invoice_status_interval": 15,
				"facilities": [
					{
						"facility_code": "MAIN",
						"allow_inventory_sync": 1,
						"allow_sales_invoice": 1,
						"allow_invoice_status": 1,
					},
					{"facility_code": "OTHER"},
				],
				"channels": [{"channel_code": "AMAZON"}],
			}
		)
		self.settings.save()

		self.unicommerce = FakeUnicommerce()
		login = reply({"access_token": "token", "expires_in": 3600})
		for patcher in (
			patch.object(client.requests, "post", self.unicommerce.post),
			patch.object(client.requests, "get", return_value=login),
			patch.object(frappe.db, "commit"),
			patch.object(frappe.db, "rollback"),
		):
			patcher.start()
			self.addCleanup(patcher.stop)

	def allow_both(self):
		for row in self.settings.facilities:
			row.allow_inventory_sync = row.allow_sales_invoice = 1
		self.settings.save()

	def last_success(self, facility_code, fieldname):
		return frappe.db.get_value(
			"Lifelong Unicommerce Facility", {"facility_code": facility_code}, fieldname
		)

	def test_inventory_only_for_allowed_facility(self):
		inventory_sync.sync_inventory()
		self.assertEqual(
			self.unicommerce.calls,
			[(inventory_sync.INVENTORY_PATH, "MAIN", {"updatedSinceInMinutes": 1440})],
		)
		log = frappe.get_last_doc(INVENTORY_LOG)
		self.assertEqual(
			(log.status, log.facility_code, log.sku_count), ("Success", "MAIN", 1)
		)
		self.assertIn("updatedSinceInMinutes", log.payload)
		self.assertIn("itemTypeSKU", log.response)
		self.assertTrue(self.last_success("MAIN", "inventory_last_success"))

	def test_one_failing_facility_does_not_stop_the_other(self):
		self.allow_both()
		self.unicommerce.down.add((inventory_sync.INVENTORY_PATH, "MAIN"))
		inventory_sync.sync_inventory()
		self.assertEqual(
			frappe.db.get_value(
				INVENTORY_LOG, {"facility_code": "MAIN"}, ["status", "error_message"]
			),
			("Failed", "Facility is down"),
		)
		self.assertFalse(self.last_success("MAIN", "inventory_last_success"))
		self.assertTrue(self.last_success("OTHER", "inventory_last_success"))

	def test_invoice_uses_package_code_from_search(self):
		sales_invoice_sync.sync_sales_invoices()
		search = self.unicommerce.to(common.SEARCH_PATH)
		self.assertEqual(
			[(call[1], call[2]["channelCode"]) for call in search], [("MAIN", "AMAZON")]
		)
		self.assertEqual(
			self.unicommerce.to(sales_invoice_sync.INVOICE_PATH),
			[
				(
					sales_invoice_sync.INVOICE_PATH,
					"MAIN",
					{"shippingPackageCode": "SP1", "return": False},
				)
			],
		)
		log = frappe.get_doc(INVOICE_LOG, {"log_type": "Get Invoice Details"})
		self.assertEqual(
			(log.status, log.channel, log.shipping_package_code, log.invoice_code),
			("Success", "AMAZON", "SP1", "INV1"),
		)

	def test_invoice_is_not_fetched_twice(self):
		sales_invoice_sync.sync_sales_invoices()
		sales_invoice_sync.sync_sales_invoices()
		self.assertEqual(len(self.unicommerce.to(sales_invoice_sync.INVOICE_PATH)), 1)

	def test_failed_invoice_is_tried_again(self):
		failing = (sales_invoice_sync.INVOICE_PATH, "MAIN")
		self.unicommerce.down.add(failing)
		sales_invoice_sync.sync_sales_invoices()
		self.assertFalse(self.last_success("MAIN", "sales_invoice_last_success"))
		self.unicommerce.down.remove(failing)
		sales_invoice_sync.sync_sales_invoices()
		self.assertTrue(self.last_success("MAIN", "sales_invoice_last_success"))

	def test_all_pages_are_fetched(self):
		self.unicommerce.packages = [
			{"code": f"SP{i}", "invoiceCode": f"INV{i}"} for i in range(250)
		]
		sales_invoice_sync.sync_sales_invoices()
		self.assertEqual(len(self.unicommerce.to(common.SEARCH_PATH)), 3)
		self.assertEqual(len(self.unicommerce.to(sales_invoice_sync.INVOICE_PATH)), 250)

	def test_no_channel_fetches_nothing(self):
		self.settings.channels = []
		self.settings.save()
		sales_invoice_sync.sync_sales_invoices()
		self.assertEqual(self.unicommerce.calls, [])
		self.assertRaises(frappe.ValidationError, sales_invoice_sync.get_sales_invoices)

	def test_invoice_status_includes_every_status(self):
		invoice_status_sync.sync_invoice_status()
		self.assertEqual(
			[(call[0], call[1]) for call in self.unicommerce.calls],
			[(common.SEARCH_PATH, "MAIN")],
		)
		payload = self.unicommerce.calls[0][2]
		self.assertEqual(
			(payload["channelCode"], payload["updatedSinceInMinutes"]), ("AMAZON", 1440)
		)
		self.assertNotIn("statuses", payload)
		log = frappe.get_last_doc(STATUS_LOG)
		self.assertEqual(
			(log.status, log.facility_code, log.channel), ("Success", "MAIN", "AMAZON")
		)
		self.assertIn("PACKED: 1, CANCELLED: 1", log.message)
		self.assertIn("INV1", log.response)
		self.assertTrue(self.last_success("MAIN", "invoice_status_last_success"))
		self.assertFalse(self.last_success("MAIN", "sales_invoice_last_success"))
		self.assertEqual(frappe.db.count(INVOICE_LOG), 0)

	def test_invoice_status_failure_is_logged(self):
		self.unicommerce.down.add((common.SEARCH_PATH, "MAIN"))
		invoice_status_sync.sync_invoice_status()
		log = frappe.get_last_doc(STATUS_LOG)
		self.assertEqual((log.status, log.error_message), ("Failed", "Facility is down"))
		self.assertFalse(self.last_success("MAIN", "invoice_status_last_success"))

	def test_invoice_status_needs_channel_and_facility(self):
		self.settings.channels = []
		self.settings.save()
		invoice_status_sync.sync_invoice_status()
		self.assertRaises(frappe.ValidationError, invoice_status_sync.get_invoice_status)
		self.settings.update({"allow_all_channels": 1, "facilities": []})
		self.settings.save()
		invoice_status_sync.sync_invoice_status()
		self.assertRaises(frappe.ValidationError, invoice_status_sync.get_invoice_status)
		self.assertEqual(self.unicommerce.calls, [])

	def test_all_channels_ticked(self):
		for channels in ([], [{"channel_code": "AMAZON"}]):
			with self.subTest(channels=channels):
				self.unicommerce.calls.clear()
				frappe.db.delete(INVOICE_LOG)
				self.settings.update({"allow_all_channels": 1, "channels": channels})
				self.settings.save()
				sales_invoice_sync.sync_sales_invoices()
				search = self.unicommerce.to(common.SEARCH_PATH)
				self.assertEqual(len(search), 1)
				self.assertNotIn("channelCode", search[0][2])
				log = frappe.get_doc(INVOICE_LOG, {"log_type": "Get Invoice Details"})
				self.assertEqual((log.channel, log.invoice_code), ("AMAZON", "INV1"))

	def test_buttons_work_only_when_enabled(self):
		buttons = (
			inventory_sync.get_inventory,
			sales_invoice_sync.get_sales_invoices,
			invoice_status_sync.get_invoice_status,
		)
		with patch.object(common, "enqueue_once", return_value=True) as enqueue:
			for button in buttons:
				self.assertIn("Started", button())
			self.assertEqual(enqueue.call_count, 3)

			self.settings.update(
				{"enable_inventory_sync": 0, "enable_sales_invoice": 0, "enable_invoice_status": 0}
			)
			self.settings.save()
			for button in buttons:
				self.assertRaises(frappe.ValidationError, button)
			self.assertEqual(enqueue.call_count, 3)

	def test_no_allowed_facility_fetches_nothing(self):
		self.settings.facilities = []
		self.settings.save()
		inventory_sync.sync_inventory()
		sales_invoice_sync.sync_sales_invoices()
		self.assertEqual(self.unicommerce.calls, [])

	def test_no_inventory_changes_is_a_success(self):
		error = {
			"code": 60004,
			"message": "INVENTORY_NOT_AVAILABLE",
			"description": "Could not find any any items",
		}
		answer = reply({"successful": False, "errors": [error], "inventorySnapshots": None})
		with patch.object(client.requests, "post", return_value=answer):
			inventory_sync.sync_inventory()
		log = frappe.get_last_doc(INVENTORY_LOG)
		self.assertEqual((log.status, log.sku_count, log.error_message), ("Success", 0, None))
		self.assertTrue(self.last_success("MAIN", "inventory_last_success"))

	def test_login_failure_is_logged(self):
		with patch.object(
			client.requests, "get", return_value=reply({"error": "bad password"}, 401)
		):
			inventory_sync.sync_inventory()
		self.assertEqual(frappe.get_last_doc(INVENTORY_LOG).status, "Failed")
		self.assertEqual(self.unicommerce.calls, [])

	def test_expired_token_logs_in_again(self):
		answers = [reply({}, 401), reply({"successful": True, "inventorySnapshots": []})]
		with patch.object(client.requests, "post", side_effect=answers) as post:
			inventory_sync.sync_inventory()
		self.assertEqual(
			[call.kwargs["headers"]["Facility"] for call in post.call_args_list],
			["MAIN", "MAIN"],
		)
		self.assertEqual(frappe.get_last_doc(INVENTORY_LOG).status, "Success")

	def test_login_keeps_token_and_open_form(self):
		open_form = frappe.get_doc(SETTINGS)
		inventory_sync.sync_inventory()
		self.assertEqual(frappe.get_doc(SETTINGS).get_password("access_token"), "token")
		open_form.save()
		self.assertTrue(self.last_success("MAIN", "inventory_last_success"))
		self.assertEqual(frappe.get_doc(SETTINGS).get_password("password"), "secret")

	def test_each_api_has_its_own_interval(self):
		start = datetime(2026, 12, 28, 10, 0)
		runs = {"inventory": [], "invoice": [], "status": []}
		for minute in range(0, 120, 5):
			now = start + timedelta(minutes=minute)
			with patch.object(common, "now_datetime", return_value=now):
				for name, module, method in (
					("inventory", inventory_sync, "inventory_scheduler"),
					("invoice", sales_invoice_sync, "sales_invoice_scheduler"),
					("status", invoice_status_sync, "invoice_status_scheduler"),
				):
					with patch.object(module, "enqueue_once") as enqueue:
						getattr(module, method)()
					if enqueue.called:
						runs[name].append(now.strftime("%H:%M"))
		self.assertEqual(runs["inventory"], ["10:00", "11:00"])
		self.assertEqual(runs["invoice"], ["10:00", "10:30", "11:00", "11:30"])
		self.assertEqual(len(runs["status"]), 8)

	def test_disabled_api_does_not_run(self):
		self.settings.enable_inventory_sync = 0
		self.settings.save()
		with patch.object(inventory_sync, "enqueue_once") as enqueue:
			inventory_sync.inventory_scheduler()
		self.assertFalse(enqueue.called)

	def test_minutes_since_last_success(self):
		now = now_datetime()
		self.assertEqual(common.get_minutes_since(None, now, 1440), 1440)
		self.assertEqual(
			common.get_minutes_since(add_to_date(now, minutes=-60), now, 1440), 65
		)
		self.assertEqual(common.get_minutes_since(add_to_date(now, days=-5), now, 1440), 1440)

	def test_invalid_settings_are_rejected(self):
		for interval in (0, 7, 1445):
			self.settings.inventory_sync_interval = interval
			self.assertRaises(frappe.ValidationError, self.settings.save)
		self.settings.inventory_sync_interval = 60
		self.settings.append("facilities", {"facility_code": " MAIN "})
		self.assertRaises(frappe.ValidationError, self.settings.save)
