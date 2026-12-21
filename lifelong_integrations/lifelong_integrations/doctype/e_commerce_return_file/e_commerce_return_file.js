// Copyright (c) 2026, Lifelong and contributors
// For license information, please see license.txt

frappe.ui.form.on("E-Commerce Return File", {
	refresh(frm) {
		frm.set_df_property("items", "cannot_add_rows", true);
		frm.set_df_property("items", "cannot_delete_rows", true);
		frm.set_df_property("recall_files", "cannot_add_rows", frm.is_new());
		if (!frm.is_new() && frm.doc.return_from !== "Flipkart") {
			frm.add_custom_button(__("Upload Invoices / Credit Notes"), () => frm.events.bulk_supplier_invoices(frm));
		}
		if (!frm.is_new() && frm.doc.return_from === "Flipkart") {
			frm.add_custom_button(__("Upload Recall Item Files"), () => frm.events.upload_recall_files(frm));
			frm.add_custom_button(__("Create Sales Orders / Delivery Notes"), () => frm.events.create_recall_documents(frm));
			frm.events.listen_flipkart(frm);
		}
		if (!frm.is_new() && frm.doc.return_from === "Amazon B2C") {
			frm.add_custom_button(__("Create Delivery Notes"), () => frm.events.create_delivery_notes(frm));
			frm.events.listen_b2c(frm);
		}
		if (frm.doc.import_message) {
			frm.dashboard.set_headline(frappe.utils.escape_html(frm.doc.import_message).replace(/\n/g, "<br>"));
		}
	},

	listen_b2c(frm) {
		if (frm._b2c_listening) return;
		frm._b2c_listening = true;
		frappe.realtime.on("ecrf_b2c_progress", (data) => {
			if (data.name !== frm.doc.name) return;
			frappe.show_progress(__("Creating Delivery Notes"), data.current, data.total, __("Invoice {0}", [data.invoice]));
		});
		frappe.realtime.on("ecrf_b2c_done", (data) => {
			if (data.name !== frm.doc.name) return;
			frappe.hide_progress();
			frappe.show_alert(
				{
					message: __("Delivery Notes: {0} created, {1} failed (see Dispatch Message on the rows)", [data.created, data.failed]),
					indicator: data.failed ? "orange" : "green",
				},
				10
			);
			frm.reload_doc();
		});
	},

	create_delivery_notes(frm) {
		const invoices = {};
		(frm.doc.items || []).forEach((r) => {
			if (r.document_type !== "FC_REMOVAL" || ["Duplicate", "Netted Off"].includes(r.status)) return;
			const inv = (invoices[r.document_number] = invoices[r.document_number] || { open: true, attached: false });
			if (r.status !== "Pending" || ["Creating", "Draft", "Submitted"].includes(r.dispatch_status)) inv.open = false;
			if (r.supplier_invoice) inv.attached = true;
		});
		const open = Object.values(invoices).filter((i) => i.open);
		const attached = open.filter((i) => i.attached).length;
		if (!open.length) {
			frappe.msgprint(__("Every FC_REMOVAL invoice of this file already has a Delivery Note (or is netted off by a cancellation)."));
			return;
		}
		const d = new frappe.ui.Dialog({
			title: __("Create Delivery Notes on the Finance site"),
			fields: [
				{
					fieldtype: "HTML",
					options: `<p>${__(
						"{0} invoice(s) have no Delivery Note yet: {1} with the Amazon invoice attached, {2} without.",
						[open.length, attached, open.length - attached]
					)}</p><p class="text-muted">${__(
						"One draft Delivery Note per invoice, from the FBA warehouse of the Ship From FC to In Transit. The Sales Invoice is made when the Delivery Note is submitted (only when the GSTINs differ). Runs in the background."
					)}</p>`,
				},
				{
					fieldtype: "Check",
					fieldname: "include_without_invoice",
					label: __("Also invoices without an attached Amazon invoice"),
					default: attached ? 0 : 1,
				},
			],
			primary_action_label: __("Create"),
			primary_action(values) {
				d.hide();
				frappe.call({
					method: "lifelong_integrations.lifelong_integrations.doctype.e_commerce_return_file.amazon_b2c.create_delivery_notes",
					args: { name: frm.doc.name, include_without_invoice: values.include_without_invoice ? 1 : 0 },
					freeze: true,
					callback: (r) => {
						const m = r.message || {};
						const lines = [__("{0} invoice(s) queued.", [(m.queued || []).length])];
						if ((m.without_invoice || []).length)
							lines.push(__("{0} skipped: no Amazon invoice attached.", [m.without_invoice.length]));
						frappe.msgprint(lines.join("<br>"), __("Create Delivery Notes"));
						frm.reload_doc();
					},
				});
			},
		});
		d.show();
	},

	upload_recall_files(frm) {
		const files = [];
		const uploader = new frappe.ui.FileUploader({
			doctype: frm.doctype,
			docname: frm.doc.name,
			folder: "Home/Attachments",
			allow_multiple: true,
			make_attachments_public: false,
			allow_toggle_private: false,
			allow_web_link: false,
			allow_take_photo: false,
			allow_google_drive: false,
			restrictions: { allowed_file_types: [".xlsx", ".csv", ".zip"] },
			upload_notes: __("Recall item-wise files (e.g. 5846414.xlsx for Recall Id SP_5846414) - several at once, or a ZIP of them"),
			on_success: (file_doc) => files.push(file_doc.name),
		});
		uploader.dialog.$wrapper.one("hidden.bs.modal", () => {
			if (!files.length) return;
			frappe.call({
				method: "lifelong_integrations.lifelong_integrations.doctype.e_commerce_return_file.flipkart_recall.add_recall_item_files",
				args: { name: frm.doc.name, files },
				freeze: true,
				freeze_message: __("Joining {0} file(s) with the report...", [files.length]),
				callback: (r) => {
					frm.reload_doc();
					frm.events.show_recall_files(r.message || {});
				},
			});
		});
	},

	show_recall_files(result) {
		const e = frappe.utils.escape_html;
		const color = { Joined: "green", "Not in Report": "orange", "Cancelled Recall": "gray", Error: "red" };
		const files = result.files || [];
		const rows = files
			.map(
				(f) => `<tr><td style="word-break: break-all">${e(f.file || "")}</td><td>${e(f.recall_id || "")}</td>
				<td><span class="indicator-pill ${color[f.status] || "gray"}">${e(__(f.status || ""))}</span></td>
				<td class="text-right">${e(String(f.item_rows || 0))}</td><td>${e(f.message || "")}</td></tr>`
			)
			.concat(
				(result.errors || []).map(
					(f) => `<tr><td style="word-break: break-all">${e(f.file || "")}</td><td></td>
					<td><span class="indicator-pill red">${__("Error")}</span></td><td></td><td>${e(f.message || "")}</td></tr>`
				)
			)
			.join("");
		const bad = files.filter((f) => f.status !== "Joined").length + (result.errors || []).length;
		const d = new frappe.ui.Dialog({
			title: __("Recall item-wise files: {0} joined", [files.filter((f) => f.status === "Joined").length]),
			indicator: bad ? "orange" : "green",
			size: "extra-large",
			fields: [{ fieldtype: "HTML", fieldname: "result" }],
		});
		d.fields_dict.result.$wrapper.html(`<div style="overflow-x: auto"><table class="table table-bordered table-sm">
			<thead><tr><th>${__("File")}</th><th>${__("Recall Id")}</th><th>${__("Status")}</th>
			<th class="text-right">${__("Item Rows")}</th><th>${__("Message")}</th></tr></thead><tbody>${rows}</tbody></table></div>`);
		d.show();
	},

	listen_flipkart(frm) {
		if (frm._fk_listening) return;
		frm._fk_listening = true;
		frappe.realtime.on("ecrf_fk_progress", (data) => {
			if (data.name !== frm.doc.name) return;
			frappe.show_progress(__("Creating Sales Orders / Delivery Notes"), data.current, data.total, __("Recall {0}", [data.recall]));
		});
		frappe.realtime.on("ecrf_fk_done", (data) => {
			if (data.name !== frm.doc.name) return;
			frappe.hide_progress();
			frappe.show_alert(
				{
					message: __("Recalls: {0} created, {1} failed (see Dispatch Message on the rows)", [data.created, data.failed]),
					indicator: data.failed ? "orange" : "green",
				},
				10
			);
			frm.reload_doc();
		});
	},

	create_recall_documents(frm) {
		frappe.confirm(
			__("Send every recall of this file without a Sales Order / Delivery Note to the Finance site? One internal Sales Order and a draft Delivery Note per recall; the Sales Invoice is made when the Delivery Note is submitted (only when the GSTINs differ)."),
			() =>
				frappe.call({
					method: "lifelong_integrations.lifelong_integrations.doctype.e_commerce_return_file.flipkart_recall.create_documents",
					args: { name: frm.doc.name },
					freeze: true,
					callback: (r) => {
						const m = r.message || {};
						const lines = [__("{0} recall(s) queued.", [(m.queued || []).length])];
						if ((m.not_ready || []).length)
							lines.push(__("{0} not ready (already sent, inwarded or without item-wise file).", [m.not_ready.length]));
						frappe.msgprint(lines.join("<br>"), __("Create Sales Orders / Delivery Notes"));
						frm.reload_doc();
					},
				})
		);
	},

	bulk_supplier_invoices(frm) {
		const ask = new frappe.ui.Dialog({
			title: __("Upload Invoices / Credit Notes"),
			fields: [
				{
					fieldtype: "HTML",
					options: `<p class="text-muted">${__(
						"Each file is matched to one document of this file by the System Ref No or Invoice Number printed in it, else by a System Ref No / Invoice Number in the file name (e.g. 30001509309.pdf), else by a Shipment ID that belongs to a single document. It becomes the Supplier Invoice of every row of that document."
					)}</p>`,
				},
				{ fieldtype: "Check", fieldname: "replace_existing", label: __("Replace a Supplier Invoice already attached") },
			],
			primary_action_label: __("Choose Files"),
			primary_action(values) {
				ask.hide();
				frm.events.upload_and_map(frm, values.replace_existing ? 1 : 0);
			},
		});
		ask.show();
	},

	upload_and_map(frm, replace_existing) {
		const file_urls = [];
		const uploader = new frappe.ui.FileUploader({
			doctype: frm.doctype,
			docname: frm.doc.name,
			folder: "Home/Attachments",
			allow_multiple: true,
			make_attachments_public: false,
			allow_toggle_private: false,
			allow_web_link: false,
			allow_take_photo: false,
			allow_google_drive: false,
			restrictions: { allowed_file_types: [".pdf", ".jpg", ".jpeg", ".png", ".zip"] },
			upload_notes: __("PDF / JPG / PNG invoices or credit notes - several at once, or a ZIP of them"),
			on_success: (file_doc) => file_urls.push(file_doc.file_url),
		});
		uploader.dialog.$wrapper.one("hidden.bs.modal", () => {
			if (!file_urls.length) return;
			frappe.call({
				method: "lifelong_integrations.lifelong_integrations.doctype.e_commerce_return_file.e_commerce_return_file.map_supplier_invoices",
				args: { name: frm.doc.name, file_urls, replace_existing },
				freeze: true,
				freeze_message: __("Matching {0} file(s)...", [file_urls.length]),
				callback: (r) => {
					frm.reload_doc();
					frm.events.show_mapping(r.message || []);
				},
			});
		});
	},

	show_mapping(results) {
		const e = frappe.utils.escape_html;
		const color = { Mapped: "green", "Already Attached": "blue", "Not Matched": "orange", Error: "red" };
		const count = (s) => results.filter((r) => r.status === s).length;
		const rows = results
			.map(
				(r) => `<tr><td style="word-break: break-all">${e(r.file)}</td>
				<td style="white-space: nowrap"><span class="indicator-pill ${color[r.status] || "gray"}">${e(__(r.status))}</span></td>
				<td style="white-space: nowrap">${e(r.document_type || "")} ${e(r.document_number || "")}</td>
				<td style="white-space: nowrap">${e(r.system_ref_no || "")}</td>
				<td class="text-right">${r.rows_updated != null ? e(String(r.rows_updated)) : ""}${r.rows_kept ? e(` (${__("kept")} ${r.rows_kept})`) : ""}</td>
				<td>${e(r.matched_by ? `${r.matched_by}: ${r.key}` : r.message || "")}</td></tr>`
			)
			.join("");
		const d = new frappe.ui.Dialog({
			title: __("Mapped {0} of {1} file(s)", [count("Mapped") + count("Already Attached"), results.length]),
			indicator: count("Not Matched") || count("Error") ? "orange" : "green",
			size: "extra-large",
			fields: [{ fieldtype: "HTML", fieldname: "result" }],
		});
		d.fields_dict.result.$wrapper.html(`<div style="overflow-x: auto"><table class="table table-bordered table-sm">
			<thead><tr><th>${__("File")}</th><th>${__("Result")}</th><th>${__("Document")}</th><th>${__("System Ref No")}</th>
			<th class="text-right">${__("Rows")}</th><th>${__("Matched By / Reason")}</th></tr></thead><tbody>${rows}</tbody></table></div>`);
		d.show();
	},
});

frappe.ui.form.on("E-Commerce Return File Item", {
	supplier_invoice(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (!row.supplier_invoice || !row.document_number) return;
		// Same Document Number in this file shares the invoice (the server does the same on save)
		(frm.doc.items || []).forEach((other) => {
			if (other.name !== row.name && !other.supplier_invoice && other.document_number === row.document_number && other.status !== "Duplicate") {
				frappe.model.set_value(other.doctype, other.name, "supplier_invoice", row.supplier_invoice);
			}
		});
	},
});
