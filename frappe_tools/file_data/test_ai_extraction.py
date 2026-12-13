import json
import os
from base64 import b64decode
from io import BytesIO
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase
from PIL import Image

from frappe_tools.ai import client
from frappe_tools.ai.test_providers import ai_task_rows, response
from frappe_tools.file_data import ai_extraction
from frappe_tools.utils import llm, save_file_always_new

DOCTYPE = ai_extraction.DOCTYPE
ANSWER = {
	"page": {"language": [{"code": "en", "name": "English", "share": 1}], "rotation": 0, "quality": "good"},
	"documents": [{
		"type": "tax_invoice",
		"sections": [
			{"key": "header", "fields": [{"k": "invoice_no", "v": "INV-1"}, {"k": "date", "v": "10.12.2026"}]},
			{"key": "line_items", "fields": [], "table": {"columns": ["a", "b"], "rows": [
				{"row": 1, "cells": [{"k": "a", "v": "1"}, {"k": "b", "v": "2"}]},
				{"row": 2, "cells": [{"k": "a", "v": "3"}]},
			]}},
		],
		"summary": {"document_no": "INV-1", "grand_total": 118},
	}],
}


def model_result(data=ANSWER):
	return {
		"data": data, "model": "Anthropic/claude-haiku", "latency_ms": 1234, "finish_reason": "end_turn",
		"usage": {"prompt_tokens": 1500, "completion_tokens": 900, "total_tokens": 2400, "cost": 0.0123},
		"response": {"usage": {"input_tokens": 1500, "output_tokens": 900, "cache_read_input_tokens": 1200}},
	}


def image_content(size=(4, 4)) -> bytes:
	buffer = BytesIO()
	Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3)).save(buffer, "PNG")
	return buffer.getvalue()


class TestFileAIExtraction(UnitTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.set_user, "Administrator")
		self.addCleanup(frappe.db.rollback)
		self.enterContext(patch.object(frappe.db, "commit"))
		self.model = self.enterContext(patch.object(ai_extraction, "call_model", return_value=model_result()))
		self.enqueue = self.enterContext(patch.object(frappe, "enqueue"))
		self.enterContext(patch.object(ai_extraction, "is_job_enqueued", return_value=False))
		self.prefix = "local-file-ai-" + frappe.generate_hash(length=8)
		self.todo = frappe.get_doc({"doctype": "ToDo", "description": self.prefix}).insert()

	def attach(self, content=None, extension="png", is_private=1):
		return save_file_always_new(f"{self.prefix}.{extension}", content or image_content(), "ToDo",
			self.todo.name, is_private=is_private)

	def user(self, *roles):
		return frappe.get_doc({
			"doctype": "User", "email": f"{frappe.generate_hash(length=8)}@{self.prefix}.local",
			"first_name": self.prefix, "send_welcome_email": 0, "roles": [{"role": role} for role in roles],
		}).insert().name

	def test_extract_creates_the_record_and_links_the_file(self):
		file = self.attach(image_content((3000, 1000)))
		self.assertEqual(ai_extraction.extract_file(file.name), file.name)

		extraction = frappe.get_doc(DOCTYPE, file.name)
		self.assertEqual(
			(extraction.status, extraction.document_type, extraction.language, extraction.page_quality),
			("Done", "tax_invoice", "English", "good"),
		)
		self.assertEqual((extraction.fields_count, extraction.attempts), (5, 1))
		self.assertEqual(
			(extraction.input_tokens, extraction.output_tokens, extraction.cache_read_tokens, extraction.latency_ms),
			(1500, 900, 1200, 1234),
		)
		self.assertAlmostEqual(extraction.cost_usd, 0.0123)
		self.assertEqual((extraction.content_hash, extraction.attached_to_name), (file.content_hash, self.todo.name))
		self.assertEqual(frappe.parse_json(extraction.summary), [ANSWER["documents"][0]["summary"]])
		self.assertEqual(frappe.parse_json(extraction.extraction), ANSWER)
		self.assertEqual(frappe.db.get_value("File", file.name, "ai_extraction"), file.name)

		call = self.model.call_args
		self.assertEqual((call.args[0], call.kwargs["reference_name"], call.kwargs["min_output_tokens"]),
			("File AI Extraction", file.name, 32000))
		image = Image.open(BytesIO(b64decode(call.kwargs["images"][0].split(",", 1)[1])))
		self.assertEqual((image.format, image.size), ("JPEG", (2048, 683)))

	def test_file_of_a_deleted_document_is_extracted(self):
		file = self.attach()
		frappe.db.delete("ToDo", self.todo.name)

		self.assertEqual(ai_extraction.extract_file(file.name), file.name)
		self.assertEqual(frappe.db.get_value(DOCTYPE, file.name, "status"), "Done")

	def test_same_content_and_prompt_is_not_extracted_again(self):
		file = self.attach()
		ai_extraction.extract_file(file.name)
		ai_extraction.extract_file(file.name)
		self.model.assert_called_once()

	def test_force_and_a_changed_prompt_extract_again(self):
		file = self.attach()
		ai_extraction.extract_file(file.name)
		ai_extraction.extract_file(file.name, force=True)
		self.assertEqual(self.model.call_count, 2)

		frappe.db.set_single_value("Document Extraction Settings", "file_ai_extraction_prompt", "Read it.")
		ai_extraction.extract_file(file.name)
		self.assertEqual(self.model.call_count, 3)
		self.assertEqual(frappe.db.get_value(DOCTYPE, file.name, "prompt_version"), ai_extraction.prompt_version("Read it."))

	def test_changed_content_hash_queues_and_extracts_again_with_a_version(self):
		file = self.attach()
		ai_extraction.extract_file(file.name)
		file.reload()
		file.content_hash = frappe.generate_hash(length=32)
		file.save()

		self.assertEqual(frappe.db.get_value(DOCTYPE, file.name, "status"), "Queued")
		job = self.enqueue.call_args
		self.assertEqual((job.kwargs["file_name"], job.kwargs["job_id"]), (file.name, f"file-ai-extraction::{file.name}"))
		self.assertEqual(job.kwargs["queue"], "long")

		self.model.return_value = model_result({**ANSWER, "documents": [{**ANSWER["documents"][0], "type": "grn"}]})
		ai_extraction.extract_file(file.name)
		self.assertEqual(self.model.call_count, 2)
		self.assertEqual(frappe.db.get_value(DOCTYPE, file.name, ["document_type", "content_hash"]),
			("grn", file.content_hash))
		versions = frappe.get_all("Version", filters={"ref_doctype": DOCTYPE, "docname": file.name}, pluck="data")
		self.assertTrue(any('"grn"' in data for data in versions))

	def test_file_save_does_not_fail_when_queueing_fails(self):
		file = self.attach()
		ai_extraction.extract_file(file.name)
		file.reload()
		file.content_hash = frappe.generate_hash(length=32)
		with patch.object(ai_extraction, "enqueue_extraction", side_effect=RuntimeError("queue down")):
			file.save()
		self.assertTrue(frappe.db.exists("Error Log", {"method": f"File AI Extraction: could not queue {file.name}"}))

	def test_object_followed_by_text_is_parsed(self):
		text = '{"page": {"quality": "fair"}, "documents": []}\nNote: the {stamp} is faint.'
		self.assertEqual(llm.safe_json_loads(text), {"page": {"quality": "fair"}, "documents": []})
		self.assertEqual(llm.safe_json_loads('Rows: [{"a": 1}, {"a": 2}] done'), [{"a": 1}, {"a": 2}])

		self.model.return_value = model_result(llm.safe_json_loads(text))
		file = self.attach()
		ai_extraction.extract_file(file.name)
		self.assertEqual(frappe.db.get_value(DOCTYPE, file.name, ["status", "page_quality"]), ("Done", "fair"))

	def test_real_client_route_logs_the_call_and_parses_text_after_the_object(self):
		settings = frappe.get_single("Document Extraction Settings")
		settings.update({"enable": 1, "max_attempts": 1, "request_timeout": 5, "task_models": ai_task_rows("local-haiku")})
		answer = {"choices": [{"message": {"content": json.dumps(ANSWER) + "\nDone. {end}"}, "finish_reason": "stop"}],
			"usage": {"prompt_tokens": 70, "completion_tokens": 30, "cost": 0.002, "prompt_tokens_details": {"cached_tokens": 50}}}
		file = self.attach()
		with (
			patch.object(ai_extraction, "call_model", client.call_model),
			patch.object(llm, "ensure_ready", return_value=settings),
			patch("requests.post", return_value=response(answer)) as post,
		):
			ai_extraction.extract_file(file.name)

		self.assertEqual(post.call_args.kwargs["json"]["max_tokens"], 32000)
		extraction = frappe.db.get_value(DOCTYPE, file.name, ["status", "cache_read_tokens", "cost_usd", "error"], as_dict=True)
		self.assertEqual((extraction.status, extraction.cache_read_tokens, extraction.cost_usd), ("Done", 50, 0.002), extraction.error)
		log = frappe.db.get_value("Document AI Call Log", {"reference_doctype": "File", "reference_name": file.name},
			["phase", "status"], as_dict=True)
		self.assertEqual((log.phase, log.status), ("File AI Extraction", "Success"))

	def test_invalid_answer_is_called_once_more_then_failed(self):
		self.model.return_value = model_result(data=None)
		file = self.attach()
		ai_extraction.extract_file(file.name)
		self.assertEqual(self.model.call_count, 2)
		extraction = frappe.db.get_value(DOCTYPE, file.name, ["status", "error", "attempts"], as_dict=True)
		self.assertEqual((extraction.status, extraction.attempts), ("Failed", 1))
		self.assertIn("documents list", extraction.error)

	def test_invalid_answer_then_valid_answer_is_done(self):
		self.model.side_effect = [model_result(data=["not", "an object"]), model_result()]
		file = self.attach()
		ai_extraction.extract_file(file.name)
		self.assertEqual(frappe.db.get_value(DOCTYPE, file.name, "status"), "Done")

	def test_non_image_and_folder_are_skipped(self):
		text_file = self.attach(b"plain text", "txt")
		self.assertIsNone(ai_extraction.extract_file(text_file.name))
		self.assertIsNone(ai_extraction.extract_file("Home"))
		self.assertFalse(ai_extraction.enqueue_extraction(text_file.name))
		self.model.assert_not_called()
		self.assertFalse(frappe.db.exists(DOCTYPE, text_file.name))

	def test_file_reader_can_read_but_not_write_the_extraction(self):
		owner, other = self.user("Desk User"), self.user("Desk User")
		file = self.attach()
		frappe.db.set_value("File", file.name, "owner", owner)
		ai_extraction.extract_file(file.name)

		frappe.set_user(owner)
		self.assertEqual(ai_extraction.get_file_extraction(file.name)["status"], "Done")
		self.assertFalse(frappe.has_permission(DOCTYPE, "write", doc=file.name))
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc(DOCTYPE, file.name).save()
		with self.assertRaises(frappe.PermissionError):
			ai_extraction.reprocess(file.name)

		frappe.set_user(other)
		with self.assertRaises(frappe.PermissionError):
			ai_extraction.get_file_extraction(file.name)

	def test_nobody_creates_or_deletes_from_desk(self):
		manager = self.user("System Manager")
		file = self.attach()
		frappe.set_user(manager)
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc({"doctype": DOCTYPE, "file": file.name, "status": "Queued"}).insert()

		frappe.set_user("Administrator")
		ai_extraction.extract_file(file.name)
		frappe.set_user(manager)
		self.assertTrue(frappe.has_permission(DOCTYPE, "write", doc=file.name))
		with self.assertRaises(frappe.PermissionError):
			frappe.delete_doc(DOCTYPE, file.name)

	def test_reprocess_queues_a_forced_extraction(self):
		file = self.attach()
		ai_extraction.extract_file(file.name)
		ai_extraction.reprocess(file.name)
		self.assertEqual(frappe.db.get_value(DOCTYPE, file.name, "status"), "Queued")
		self.assertTrue(self.enqueue.call_args.kwargs["force"])

	def test_bulk_queues_only_large_images_without_an_extraction(self):
		large, extracted, qrcode = (self.attach(image_content((120, 120))) for _ in range(3))
		small = self.attach()
		ai_extraction.extract_file(extracted.name)
		frappe.db.set_value("File", qrcode.name, {"attached_to_doctype": "Sales Invoice", "attached_to_field": "qrcode_image"})
		queued = []
		with patch.object(ai_extraction, "enqueue_extraction", side_effect=lambda name: queued.append(name) or True):
			count = ai_extraction.enqueue_bulk(limit=100000, attached_to_doctype="ToDo")
			ai_extraction.enqueue_bulk(limit=100000, attached_to_doctype="Sales Invoice")

		self.assertGreaterEqual(count, 1)
		self.assertIn(large.name, queued)
		self.assertNotIn(small.name, queued)
		self.assertNotIn(extracted.name, queued)
		self.assertNotIn(qrcode.name, queued)

	def test_deleting_the_file_deletes_its_extraction(self):
		file = self.attach()
		ai_extraction.extract_file(file.name)
		self.todo.delete()
		self.assertFalse(frappe.db.exists("File", file.name))
		self.assertFalse(frappe.db.exists(DOCTYPE, file.name))
