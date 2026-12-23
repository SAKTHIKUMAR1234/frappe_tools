import frappe
from frappe.model.document import Document


class FileAIExtraction(Document):
	pass


def on_doctype_update():
	# Every cancel and delete reads this Dynamic Link's distinct types, then looks up its documents.
	frappe.db.add_index("File AI Extraction", ["attached_to_doctype", "attached_to_name"])
