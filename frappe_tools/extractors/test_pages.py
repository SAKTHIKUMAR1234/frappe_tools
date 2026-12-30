from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from frappe_tools.extractors import pipeline

HEADER = [
	{"fieldname": "invoice_no", "fieldtype": "Data"},
	{"fieldname": "invoice_value", "fieldtype": "Currency"},
]
TABLES = [{"table": "lines", "columns": []}]


def page(rows, **fields):
	return {
		"fields": [{"fieldname": name, "value": value, "page": 1} for name, value in fields.items()],
		"tables": {"lines": [{"description": row, "qty": 1, "page": 1} for row in rows]},
	}


class TestPages(TestCase):
	def test_pages_become_one_result(self):
		data = pipeline.merge_pages(
			[
				page(["A", "B"], invoice_no="7", invoice_value=650),
				page(["C"], invoice_no="", invoice_value=None),
				page(["D"], invoice_no="8", invoice_value=590),
			],
			HEADER,
		)
		self.assertEqual(
			{field["fieldname"]: (field["value"], field["page"]) for field in data["fields"]},
			{"invoice_no": ("7", 1), "invoice_value": (650, 1)},
		)
		rows = pipeline.result_to_lines(data, TABLES)
		self.assertEqual(
			[(row["row_no"], row["description"], row["source_page"]) for row in rows],
			[(1, "A", 1), (2, "B", 1), (3, "C", 2), (4, "D", 3)],
		)

	def test_page_without_a_result_is_skipped(self):
		self.assertEqual(
			pipeline.merge_pages([None, {"fields": None, "tables": None}], HEADER), {"fields": [], "tables": {}}
		)

	def run_extraction(self, one_page_per_request):
		doc = MagicMock(target_doctype="ZZ", pages=[SimpleNamespace(image="1"), SimpleNamespace(image="2")])
		plugin = MagicMock(one_page_per_request=one_page_per_request)
		plugin.schema.return_value = {"header": HEADER, "tables": TABLES}
		reply = {"data": page(["A"]), "model": "zz", "usage": {"total_tokens": 10, "cost": 0.5}}
		with (
			patch.object(pipeline, "frappe") as frappe,
			patch.object(pipeline, "get_plugin", return_value=plugin),
			patch.object(pipeline, "ExtractionContext"),
			patch.object(pipeline, "S"),
			patch.object(pipeline, "build_user_prompt", return_value="prompt"),
			patch.object(pipeline, "file_to_data_url", side_effect=lambda image: image),
			patch.object(pipeline, "publish"),
			patch.object(pipeline.llm, "call_vision", return_value=reply) as call,
		):
			frappe.get_doc.return_value = doc
			pipeline.run("ZZ-1")
		self.assertEqual(doc.status, "Review")
		return doc, [entry.args[0] for entry in call.call_args_list]

	def test_one_request_holds_all_pages_unless_the_plugin_asks(self):
		doc, requests = self.run_extraction(False)
		self.assertEqual((requests, doc.total_tokens, doc.cost_usd), ([["1", "2"]], 10, 0.5))
		doc, requests = self.run_extraction(True)
		self.assertEqual((requests, doc.total_tokens, doc.cost_usd), ([["1"], ["2"]], 20, 1.0))
