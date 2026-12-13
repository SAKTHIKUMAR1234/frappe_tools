const AI_EXTRACTION_COLORS = { Queued: "blue", Extracting: "orange", Done: "green", Failed: "red" };

frappe.ui.form.on("File", {
	refresh(frm) {
		if (frm.is_new() || frm.doc.is_folder) return;
		show_ai_extraction(frm);
		if (frappe.user.has_role("System Manager") && frappe.utils.is_image_file(frm.doc.file_name || frm.doc.file_url)) {
			frm.add_custom_button(__("Reprocess AI Extraction"), () => reprocess_ai_extraction(frm));
		}
	},
});

function show_ai_extraction(frm) {
	frappe
		.call("frappe_tools.file_data.ai_extraction.get_file_extraction", { file: frm.doc.name })
		.then(({ message: extraction }) => {
			if (!extraction || frm.doc.name !== extraction.file) return;
			const label = __("AI Extraction: {0}", [__(extraction.status)]);
			const text = frappe.user.has_role("System Manager")
				? frappe.utils.get_form_link("File AI Extraction", extraction.name, true, label)
				: label;
			frm.dashboard.add_indicator(text, AI_EXTRACTION_COLORS[extraction.status] || "gray");
		});
}

function reprocess_ai_extraction(frm) {
	frappe
		.call("frappe_tools.file_data.ai_extraction.reprocess", { file_name: frm.doc.name })
		.then(({ message }) => {
			frappe.show_alert({ message, indicator: "green" });
			frm.reload_doc();
		});
}
