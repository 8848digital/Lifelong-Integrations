# Copyright (c) 2026, 8848 Digital LLP and contributors
# For license information, please see license.txt

"""Shared steps of the scheduled UniCommerce APIs (inventory, sales invoice and invoice status)."""

import math
from collections import Counter

import frappe
import requests
from frappe import _
from frappe.utils import cint, get_datetime, now_datetime

from lifelong_integrations.lifelong_integrations.api.decathlon_api.unicommerce_client import (
    UNICOMMERCE_SETTINGS, get_unicommerce_connection, get_unicommerce_error,
    parse_json, post_to_unicommerce, to_log_text)
from lifelong_integrations.lifelong_integrations.doctype.lifelong_integration_settings.lifelong_integration_settings import (
    SCHEDULER_TICK_MINUTES, is_run_due)

FIRST_RUN_MINUTES = 1440
SEARCH_PATH = "/oms/shippingPackage/search"
SEARCH_MAX_MINUTES = 14 * 24 * 60
SEARCH_PAGE_LENGTH = 100
# Fetch a little more than the time since the last success, so nothing falls between two runs
OVERLAP_MINUTES = 5
JOB_TIMEOUT = 60 * 60


def start_scheduled_run(prefix):
	"""
	Check whether the automatic run of an API is due and, if so, save the
	time as its Last Automatic Run.

	Parameters:
	        prefix (str, required): "inventory_sync", "sales_invoice" or "invoice_status".

	Returns:
	        bool: True if the API should run now.
	"""
	settings = frappe.get_doc(UNICOMMERCE_SETTINGS)
	interval = cint(settings.get(f"{prefix}_interval"))
	if not cint(settings.get(f"enable_{prefix}")) or interval < SCHEDULER_TICK_MINUTES:
		return False

	now = now_datetime()
	last_run = f"{prefix}_last_run"
	if not is_run_due(settings.get(last_run), interval, now):
		return False

	frappe.db.set_single_value(
		UNICOMMERCE_SETTINGS, last_run, str(now), update_modified=False
	)
	frappe.db.commit()
	return True


def enqueue_once(method, job_id):
	"""
	Run a method in the long queue, unless it is already waiting or running.

	Returns:
	        bool: False if it was already waiting or running.
	"""
	return bool(
		frappe.enqueue(
			method, queue="long", timeout=JOB_TIMEOUT, job_id=job_id, deduplicate=True
		)
	)


def start_from_button(method, job_id):
	"""Run a method in the background and return the message for the user."""
	if enqueue_once(method, job_id):
		return _(
			"Started in the background. The result will be in the logs in a few minutes."
		)
	return _("Already running. The result will be in the logs in a few minutes.")


def get_minutes_since(last_success, now, maximum):
	"""
	Minutes to ask UniCommerce for: since the facility's last success, or
	the last 24 hours if it never succeeded.

	Parameters:
	        last_success (datetime | None, required): Start of the last successful fetch.
	        now (datetime, required): Current time.
	        maximum (int, required): Most minutes to ask for.

	Returns:
	        int: Value for updatedSinceInMinutes.
	"""
	if not last_success:
		return FIRST_RUN_MINUTES
	minutes = (
		math.ceil((now - get_datetime(last_success)).total_seconds() / 60) + OVERLAP_MINUTES
	)
	return min(max(minutes, OVERLAP_MINUTES), maximum)


def connect(log_doctype):
	"""
	Log in to UniCommerce. A failure is written to the given log.

	Returns:
	        dict | None: Connection for call_unicommerce, or None if it failed.
	"""
	try:
		return get_unicommerce_connection()
	except Exception as exc:
		frappe.db.rollback()
		create_log(
			log_doctype,
			title="Could not log in to UniCommerce",
			status="Failed",
			message="Nothing was fetched in this run.",
			error_message=str(exc),
			traceback=frappe.get_traceback(),
		)
		return None


def call_unicommerce(connection, path, payload, facility_code, empty_error=None):
	"""
	POST to a UniCommerce API for one facility. Never raises.

	Parameters:
	        connection (dict, required): From connect().
	        path (str, required): API path after /services/rest/v1.
	        payload (dict, required): Request payload.
	        facility_code (str, required): Sent as the Facility header.
	        empty_error (str, optional): Error UniCommerce sends when there is
	                simply nothing to return; counted as a success.

	Returns:
	        tuple[dict | None, dict]: The response if it was successful, and the
	        log values of the call (status, payload, response, error, ...).
	"""
	url = connection["base_url"] + path
	log = {
		"facility_code": facility_code,
		"request_url": url,
		"payload": payload,
		"status": "Failed",
	}

	try:
		response = post_to_unicommerce(connection, payload, url, facility_code)
	except Exception as exc:
		is_network_error = isinstance(exc, requests.exceptions.RequestException)
		log["message"] = (
			"Could not connect to UniCommerce." if is_network_error else "The call failed."
		)
		log["error_message"] = str(exc)
		log["traceback"] = frappe.get_traceback()
		return None, log

	data = parse_json(response)
	log["http_status"] = response.status_code

	if not isinstance(data, dict):
		log["response"] = response.text
		log[
			"error_message"
		] = f"HTTP {response.status_code}: UniCommerce returned a response that is not valid JSON."
		return None, log

	log["response"] = data
	errors = data.get("errors") or []
	is_empty = bool(empty_error and errors) and all(
		error.get("message") == empty_error for error in errors
	)
	if not response.ok or not (data.get("successful") or is_empty):
		log["error_message"] = get_unicommerce_error(data)
		return None, log

	log["status"] = "Success"
	return data, log


def search_packages(
	connection, facility_code, channel, minutes, log_doctype, statuses=None, **log_values
):
	"""
	Find the shipping packages updated in the last `minutes`, page by page,
	with one log per page.

	https://documentation.unicommerce.com/docs/shippingpackage-search.html

	Parameters:
	        connection (dict, required): From connect().
	        facility_code (str, required): Sent as the Facility header.
	        channel (str | None, required): Channel code; None for all channels.
	        minutes (int, required): Value for updatedSinceInMinutes.
	        log_doctype (str, required): Where the calls are logged.
	        statuses (list, optional): Package statuses to find; all if empty.
	        **log_values: More values for every log.

	Returns:
	        tuple[list, bool]: The packages, and whether all of them were found.
	"""
	packages = {}
	source = f"{facility_code} / {channel or 'All channels'}"

	while True:
		payload = {
			"updatedSinceInMinutes": minutes,
			"searchOptions": {
				"displayStart": len(packages),
				"displayLength": SEARCH_PAGE_LENGTH,
				"getCount": True,
			},
		}
		if statuses:
			payload["statuses"] = statuses
		if channel:
			payload["channelCode"] = channel
		data, log = call_unicommerce(connection, SEARCH_PATH, payload, facility_code)
		log.update(channel=channel, **log_values)

		if data is None:
			log["title"] = f"{source}: could not search shipping packages"
			create_log(log_doctype, **log)
			return list(packages.values()), False

		page = data.get("elements") or []
		total = data.get("totalRecords") or 0
		found_before = len(packages)
		packages.update({package["code"]: package for package in page if package.get("code")})

		log["title"] = f"{source}: found {len(page)} shipping package(s)"
		log[
			"message"
		] = f"Packages updated in the last {minutes} minutes: {len(packages)} of {total or len(packages)}."
		counts = Counter(package.get("status") or "No status" for package in page)
		if counts:
			log["message"] += "\n" + ", ".join(
				f"{status}: {count}" for status, count in counts.items()
			)

		is_last = len(packages) >= total if total else len(page) < SEARCH_PAGE_LENGTH
		is_stuck = not is_last and len(packages) == found_before
		if is_stuck:
			log["status"] = "Failed"
			log[
				"error_message"
			] = "UniCommerce returned no new packages on this page, so some are missing."
		create_log(log_doctype, **log)

		if is_last or is_stuck:
			return list(packages.values()), is_last


def create_log(log_doctype, **values):
	"""Create a log and commit it straight away, so it is kept if a later step fails."""
	for fieldname in ("payload", "response"):
		values[fieldname] = to_log_text(values.get(fieldname))
	frappe.get_doc({"doctype": log_doctype, **values}).insert(ignore_permissions=True)
	frappe.db.commit()


def save_last_success(row, fieldname, started_on):
	"""Save when the last successful fetch of a facility started."""
	frappe.db.set_value(
		row.doctype, row.name, fieldname, started_on, update_modified=False
	)
	frappe.db.commit()
