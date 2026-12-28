// Copyright (c) 2026, 8848 Digital LLP and contributors
// For license information, please see license.txt

frappe.ui.form.on("Lifelong Unicommerce Settings", {
	refresh(frm) {
		const api = "lifelong_integrations.lifelong_integrations.api.unicommerce_api";
		if (frm.doc.enable_inventory_sync) {
			frm.add_custom_button(__("Get Inventory"), () =>
				frm.events.run_api(frm, `${api}.inventory_sync.get_inventory`)
			);
		}
		if (frm.doc.enable_sales_invoice) {
			frm.add_custom_button(__("Get Sales Invoices"), () =>
				frm.events.run_api(frm, `${api}.sales_invoice_sync.get_sales_invoices`)
			);
		}
		if (frm.doc.enable_invoice_status) {
			frm.add_custom_button(__("Get Invoice Status"), () =>
				frm.events.run_api(frm, `${api}.invoice_status_sync.get_invoice_status`)
			);
		}
	},
	run_api(frm, method) {
		if (frm.is_dirty()) {
			frappe.msgprint(__("Save the settings first."));
			return;
		}
		frappe.call({
			method,
			callback: (r) => r.message && frappe.msgprint(r.message),
		});
	},
});
