# Copyright (c) 2026, 8848 Digital LLP and contributors
# For license information, please see license.txt

from datetime import datetime

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import (add_days, cint, get_datetime, getdate, now_datetime,
                          today)

INTEGRATION_SETTINGS = "Lifelong Integration Settings"
# Integrations that cannot work without an order period
ORDER_PERIOD_REQUIRED = ("Decathlon",)
# Scheduler methods run every 5 minutes (see hooks.py) and check if a run is due
SCHEDULER_TICK_MINUTES = 5


class LifelongIntegrationSettings(Document):
	"""One record per integration, named after it, e.g. "Decathlon"."""

	def validate(self):
		"""Check the order period and scheduler interval, where they are used."""
		has_period = cint(self.no_of_days_to_get_orders) or self.start_date or self.end_date
		if has_period or self.integration in ORDER_PERIOD_REQUIRED:
			validate_order_period(self)
		if cint(self.enable_auto_sync):
			validate_scheduler_interval(
				self.scheduler_interval, _("Scheduler Interval (Minutes)")
			)
		self.keep_last_auto_run()

	def keep_last_auto_run(self):
		"""The scheduler writes this directly to the database, so a form opened
		before the last run must not put the older time back."""
		if not self.is_new():
			self.last_auto_run = frappe.db.get_value(self.doctype, self.name, "last_auto_run")


def validate_scheduler_interval(interval, label):
	"""Allow only intervals the 5-minute scheduler check can keep to."""
	interval = cint(interval)
	if interval < SCHEDULER_TICK_MINUTES or interval % SCHEDULER_TICK_MINUTES:
		frappe.throw(
			_("{0} must be a multiple of {1}, e.g. 15, 30 or 60.").format(
				label, SCHEDULER_TICK_MINUTES
			),
			title=_("Scheduler Interval"),
		)


def start_scheduled_run(integration):
	"""
	Check whether the automatic run of an integration is due and, if so, save
	the time as Last Automatic Run. Call it first in the integration's
	scheduler method and stop when it returns False.

	The time is saved before the run, so a failing run also waits for the
	next interval.

	Parameters:
	        integration (str, required): Option in the Integration field.

	Returns:
	        bool: True if the integration should run now.
	"""
	settings = frappe.db.get_value(
		INTEGRATION_SETTINGS,
		integration,
		["enable_auto_sync", "scheduler_interval", "last_auto_run"],
		as_dict=True,
	)
	if (
		not settings
		or not settings.enable_auto_sync
		or settings.scheduler_interval < SCHEDULER_TICK_MINUTES
	):
		return False

	now = now_datetime()
	if not is_run_due(settings.last_auto_run, settings.scheduler_interval, now):
		return False

	# "modified" is left alone, so a settings form open meanwhile can still be saved.
	frappe.db.set_value(
		INTEGRATION_SETTINGS, integration, "last_auto_run", now, update_modified=False
	)
	frappe.db.commit()
	return True


def is_run_due(last_run, interval, now):
	"""
	Check whether a new interval has started since the last run. Time is
	split into fixed blocks of `interval` minutes (60: 10:00, 11:00, ...)
	instead of measuring from the last run, so runs do not drift later when
	the scheduler starts a few seconds or minutes late.

	Parameters:
	        last_run (datetime | str | None, required): Previous automatic run.
	        interval (int, required): Minutes between runs.
	        now (datetime, required): Current time.

	Returns:
	        bool: True if the job should run now.
	"""
	if not last_run:
		return True

	def block(value):
		return int((value - datetime(1970, 1, 1)).total_seconds() // 60) // interval

	return block(now) != block(get_datetime(last_run))


def validate_order_period(settings):
	"""Allow exactly one way of choosing which orders to fetch: either
	No. of Days to get orders, or Start Date and End Date."""
	has_days = cint(settings.no_of_days_to_get_orders) > 0
	has_dates = bool(settings.start_date or settings.end_date)

	if has_days and has_dates:
		frappe.throw(
			_(
				"Fill either No. of Days to get orders, or Start Date and End Date, not both. "
				"Clear No. of Days to get orders to use Start Date and End Date, or clear "
				"Start Date and End Date to use No. of Days to get orders."
			),
			title=_("Orders to Fetch"),
		)

	if not has_days and not has_dates:
		frappe.throw(
			_(
				"Fill either No. of Days to get orders, or Start Date and End Date, "
				"to choose which orders to fetch."
			),
			title=_("Orders to Fetch"),
		)

	if has_dates:
		if not (settings.start_date and settings.end_date):
			frappe.throw(
				_(
					"Fill both Start Date and End Date, or clear them and use No. of Days to get orders."
				),
				title=_("Orders to Fetch"),
			)

		if getdate(settings.start_date) > getdate(settings.end_date):
			frappe.throw(_("Start Date cannot be after End Date."), title=_("Orders to Fetch"))


def get_order_period(settings):
	"""Return (start_date, end_date) for fetching orders.

	With No. of Days to get orders = N, the period runs from N days before
	today until today. Otherwise the Start Date and End Date are used.
	"""
	validate_order_period(settings)

	days = cint(settings.no_of_days_to_get_orders)
	if days > 0:
		return getdate(add_days(today(), -days)), getdate(today())

	return getdate(settings.start_date), getdate(settings.end_date)
