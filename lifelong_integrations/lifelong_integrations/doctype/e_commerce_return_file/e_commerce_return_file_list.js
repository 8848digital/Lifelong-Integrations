frappe.listview_settings["E-Commerce Return File"] = {
	add_fields: ["pending_rows", "inwarded_rows", "total_rows"],
	get_indicator(doc) {
		if (doc.pending_rows) return [__("Pending Inward"), "orange", "pending_rows,>,0"];
		return [__("Completed"), "green", "pending_rows,=,0"];
	},
};
