// Copyright (c) 2022, Shridhar Patil and contributors
// For license information, please see license.txt

frappe.ui.form.on('WhatsApp Templates', {
	validate: function (frm) {
		const example = "Ravi,10 AM,04 Oct 2026 07:24 PM";

		// a media header needs a sample file.
		if (["IMAGE", "DOCUMENT"].includes(frm.doc.header_type) && !frm.doc.sample) {
			frappe.throw(__("Header Type {0} needs a sample file for Meta review. Attach one in Sample.", [frm.doc.header_type]));
		}

		// Template Label must make a valid Meta name (new docs).
		if (frm.is_new()) {
			const actual = (frm.doc.template_name || "").trim().toLowerCase().replace(/ /g, "_");
			if (!actual || !/^[a-z0-9_]+$/.test(actual)) {
				frappe.throw(__("Template Label can use only letters, numbers and spaces. Remove any other characters (e.g. hyphens)."));
			}
		}

		// TEXT header with a variable needs a Sample. Only enforce
		if (frm.is_new() && frm.doc.header_type === "TEXT" && /\{\{\s*\d+\s*\}\}/.test(frm.doc.header || "") && !frm.doc.sample) {
			frappe.throw(__("The Header text contains a variable, so a Sample value is required."));
		}

		(frm.doc.buttons || []).forEach((btn, i) => {
			const n = i + 1;
			if (btn.button_type === "Call Phone" && !btn.phone_number) {
				frappe.throw(__("Button {0} (Call Phone): Phone Number is required.", [n]));
			}
			if (btn.button_type === "Visit Website") {
				if (!btn.website_url) {
					frappe.throw(__("Button {0} (Visit Website): Website URL is required.", [n]));
				}
				if (btn.url_type === "Dynamic") {
					if (!/\{\{\s*\d+\s*\}\}/.test(btn.website_url || "")) {
						frappe.throw(__("Button {0} (Visit Website, Dynamic): the URL must contain a variable placeholder.", [n]));
					}
					if (!btn.example_url) {
						frappe.throw(__("Button {0} (Visit Website, Dynamic): an Example URL is required.", [n]));
					}
				}
			}
			if (btn.button_type === "Flow" && !btn.flow) {
				frappe.throw(__("Button {0} (Flow): select a WhatsApp Flow.", [n]));
			}
			if (btn.button_type === "Multi-Product Message") {
				const parts = (btn.product_ids || "").split(",");
				const ids = parts.map(p => p.trim()).filter(p => p);
				if (!ids.length) {
					frappe.throw(__("Button {0} (Multi-Product Message): add at least one Product ID (comma-separated retailer IDs from Commerce Manager).", [n]));
				}
				if (parts.some(p => !p.trim())) {
					frappe.throw(__("Button {0} (Multi-Product Message): remove the blank Product ID (no empty entries or trailing commas).", [n]));
				}
				if (ids.length > 30) {
					frappe.throw(__("Button {0} (Multi-Product Message): up to 30 Product IDs are allowed (got {1}).", [n, ids.length]));
				}
				if (!btn.thumbnail_product_retailer_id) {
					frappe.throw(__("Button {0} (Multi-Product Message): Thumbnail Product Retailer ID is required.", [n]));
				} else if (!ids.includes(btn.thumbnail_product_retailer_id.trim())) {
					frappe.throw(__("Button {0} (Multi-Product Message): the Thumbnail Product Retailer ID must be one of the Product IDs.", [n]));
				}
				if (btn.mpm_header && btn.mpm_header.trim().length > 24) {
					frappe.throw(__("Button {0} (Multi-Product Message): Product List Heading must be 24 characters or fewer.", [n]));
				}
			}
			if (btn.button_type === "Catalog" && !btn.thumbnail_product_retailer_id) {
				frappe.throw(__("Button {0} (Catalog): Thumbnail Product Retailer ID is required.", [n]));
			}
		});

		
		const body = frm.doc.template || "";
		const nums = (body.match(/\{\{\s*\d+\s*\}\}/g) || []).map(m => parseInt(m.replace(/\D/g, ""), 10));
		const distinct = Array.from(new Set(nums)).sort((a, b) => a - b);
		const n = distinct.length;

		for (let i = 0; i < n; i++) {
			if (distinct[i] !== i + 1) {
				frappe.throw(__("Template variables must be numbered sequentially starting at {{1}} with no gaps."));
			}
		}

		const raw = frm.doc.sample_values || "";
		if (n === 0) {
			if (raw.trim()) {
				frappe.throw(__("The template body has no variables, so Sample Values must be empty."));
			}
			frm.doc.sample_values = "";
			return;
		}
		if (/[\r\n]/.test(raw)) {
			frappe.throw(__("Sample Values must be on a single line. Write one value per variable, separated by commas. Example: ") + example);
		}
		const values = raw.split(",").map(v => v.trim());
		if (!raw.trim() || values.length !== n || values.some(v => v === "")) {
			const got = raw.trim() ? values.length : 0;
			frappe.throw(__("The template has {0} variable(s) but Sample Values has {1}. Write one value per variable on one line, separated by commas (no comma inside a value). Example: {2}", [n, got, example]));
		}
	},

	refresh: function(frm) {
		// Meta's edit limit note, built on the server in the user's time zone.
		const edit_status = frm.doc.__onload && frm.doc.__onload.meta_edit_status;
		if (frm.is_new() || !edit_status) return;

		frm.set_intro(edit_status.message, edit_status.color);
	},

	before_save: function(frm) {
		// Warn before an edit Meta's limit may refuse; "Save Anyway" saves once without asking again.
		if (frm.is_new() || frm.skip_meta_edit_warning) {
			frm.skip_meta_edit_warning = false;
			return;
		}
		return frm.call("get_meta_edit_warning").then((r) => {
			if (!r.message) return;
			frappe.validated = false;
			frappe.warn(__("Meta Edit Limit"), r.message, () => {
				frm.skip_meta_edit_warning = true;
				frm.save();
			}, __("Save Anyway"));
		});
	}
});
