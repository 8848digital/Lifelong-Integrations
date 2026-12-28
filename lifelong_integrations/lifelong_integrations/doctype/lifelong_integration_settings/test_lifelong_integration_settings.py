# Copyright (c) 2026, 8848 Digital LLP and Contributors
# See license.txt

from datetime import datetime, timedelta
from itertools import pairwise
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from lifelong_integrations.lifelong_integrations.api.decathlon_api import \
    get_orders as api
from lifelong_integrations.lifelong_integrations.doctype.lifelong_integration_settings import \
    lifelong_integration_settings as controller

SETTINGS = "Lifelong Integration Settings"


class TestLifelongIntegrationSettings(FrappeTestCase):
	def setUp(self):
		"""Start from working Decathlon settings that have never run."""
		frappe.db.delete(SETTINGS)
		if not frappe.db.exists("Lifelong Integration", "Decathlon"):
			frappe.get_doc(
				{"doctype": "Lifelong Integration", "integration_name": "Decathlon"}
			).insert()
		self.settings = frappe.get_doc(
			{
				"doctype": SETTINGS,
				"integration": "Decathlon",
				"url": "example.test",
				"token": "test",
				"enable_auto_sync": 1,
				"scheduler_interval": 60,
				"no_of_days_to_get_orders": 3,
			}
		).insert()

	def run_scheduler(self, minutes, late_seconds=0):
		"""Call the scheduler every 5 minutes from 10:00; return the times it ran."""
		start = datetime(2026, 12, 27, 10, 0)
		runs = []
		for minute in range(0, minutes, 5):
			now = start + timedelta(minutes=minute, seconds=late_seconds if minute % 10 else 0)
			with (
				patch.object(controller, "now_datetime", return_value=now),
				patch.object(api, "get_orders") as get_orders,
				patch.object(frappe.db, "commit"),
			):
				api.get_orders_scheduler()
			if get_orders.called:
				runs.append(now.strftime("%H:%M"))
		return runs

	def set_interval(self, interval):
		self.settings.scheduler_interval = interval
		self.settings.save()

	def test_named_after_integration_and_only_one_each(self):
		self.assertEqual(self.settings.name, "Decathlon")
		self.assertRaises(frappe.DuplicateEntryError, frappe.copy_doc(self.settings).insert)

	def test_user_and_password(self):
		self.settings.update({"user": "someone", "password": "secret"})
		self.settings.save()
		saved = frappe.get_doc(SETTINGS, "Decathlon")
		self.assertEqual(saved.user, "someone")
		self.assertNotEqual(saved.password, "secret")
		self.assertEqual(saved.get_password("password"), "secret")

	def test_runs_every_hour(self):
		self.assertEqual(
			self.run_scheduler(180, late_seconds=50), ["10:00", "11:00", "12:00"]
		)

	def test_changed_interval_is_used(self):
		self.set_interval(30)
		self.assertEqual(self.run_scheduler(90), ["10:00", "10:30", "11:00"])

	def test_interval_not_dividing_an_hour(self):
		self.set_interval(45)
		runs = [datetime.strptime(run, "%H:%M") for run in self.run_scheduler(300)][1:]
		self.assertEqual({b - a for a, b in pairwise(runs)}, {timedelta(minutes=45)})

	def test_does_not_run_when_off_or_missing(self):
		self.settings.enable_auto_sync = 0
		self.settings.save()
		self.assertEqual(self.run_scheduler(120), [])
		self.settings.delete()
		self.assertEqual(self.run_scheduler(120), [])

	def test_failed_run_is_logged_and_waits_for_next_interval(self):
		now = datetime(2026, 12, 27, 10, 0)
		with (
			patch.object(controller, "now_datetime", return_value=now),
			patch.object(api, "get_orders", side_effect=Exception("down")),
			patch.object(api, "create_decathlon_log") as log,
			patch.object(frappe.db, "commit"),
			patch.object(frappe.db, "rollback"),
		):
			api.get_orders_scheduler()
			api.get_orders_scheduler()
		self.assertEqual(log.call_count, 1)

	def test_open_form_can_be_saved_after_a_run(self):
		open_form = frappe.get_doc(SETTINGS, "Decathlon")
		self.run_scheduler(5)
		open_form.save()
		self.assertEqual(
			frappe.db.get_value(SETTINGS, "Decathlon", "last_auto_run"),
			datetime(2026, 12, 27, 10, 0),
		)

	def test_invalid_intervals_are_rejected(self):
		for interval in (0, 3, 7, 61):
			self.assertRaises(frappe.ValidationError, self.set_interval, interval)

	def test_order_period(self):
		self.settings.update({"start_date": "2026-10-25", "end_date": "2026-10-28"})
		self.assertRaises(frappe.ValidationError, self.settings.save)
		self.settings.update(
			{"no_of_days_to_get_orders": 0, "start_date": None, "end_date": None}
		)
		self.assertRaises(frappe.ValidationError, self.settings.save)

	def test_other_integrations_need_no_order_period(self):
		doc = frappe.new_doc(SETTINGS)
		doc.integration = "Another"
		doc.validate()
