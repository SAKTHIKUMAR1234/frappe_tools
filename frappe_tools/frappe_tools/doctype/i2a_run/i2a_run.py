import frappe
from frappe.model.document import Document


class I2ARun(Document):
	pass


def on_doctype_update():
	# Every cancel and delete reads this Dynamic Link's distinct types, then looks up its documents.
	frappe.db.add_index("I2A Run", ["reference_doctype", "reference_name"])
