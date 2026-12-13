"""File AI Extraction: one model call turns one image File into one JSON record with bounding boxes."""

import hashlib
import json
import os
from base64 import b64encode
from io import BytesIO

import frappe
from frappe import _
from frappe.query_builder import Criterion, DocType
from frappe.query_builder.functions import Coalesce, IfNull, Lower
from frappe.utils import cint, flt, now_datetime
from frappe.utils.background_jobs import is_job_enqueued
from PIL import Image, ImageOps

from frappe_tools.ai.client import call_model
from frappe_tools.frappe_tools.doctype.document_extraction_settings.document_extraction_settings import (
	get_prompt,
)

DOCTYPE = "File AI Extraction"
TASK = "File AI Extraction"
USER_PROMPT = "Extract this document now. Return only the JSON object."
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".heic", ".heif")
MAX_IMAGE_SIDE = 2048
JPEG_QUALITY = 88
OUTPUT_TOKENS = 32000
JOB_TIMEOUT = 1800
BULK_MIN_BYTES = 20 * 1024
FILE_FIELDS = ["name", "file_name", "file_url", "is_folder", "content_hash", "attached_to_doctype", "attached_to_name"]


def readable_extensions() -> list[str]:
	"""Image extensions that PIL can open on this server."""
	registered = Image.registered_extensions()
	return [extension for extension in IMAGE_EXTENSIONS if extension in registered]


def is_image(file) -> bool:
	extension = os.path.splitext((file.file_name or file.file_url or "").lower())[1]
	return not file.is_folder and extension in readable_extensions()


def prompt_version(prompt: str) -> str:
	return hashlib.sha256(prompt.encode()).hexdigest()[:12]


def extract_file(file_name: str, force: bool = False) -> str | None:
	"""Extract one image File into its File AI Extraction and return the extraction name.

	Skips non-images, and Files already extracted from the same content with the same prompt unless `force`.
	Commits before the model call so no lock is held while it runs.
	"""
	file = frappe.db.get_value("File", file_name, FILE_FIELDS, as_dict=True)
	if not file or not is_image(file):
		return None

	prompt = get_prompt(TASK)
	version = prompt_version(prompt)
	existing = frappe.db.get_value(DOCTYPE, file_name, ["status", "content_hash", "prompt_version"], as_dict=True)
	if not force and existing and (existing.status, existing.content_hash, existing.prompt_version) == (
		"Done", file.content_hash, version
	):
		return file_name

	extraction = mark_status(file, "Extracting")
	extraction.db_set("attempts", cint(extraction.attempts) + 1, update_modified=False)
	frappe.db.commit()

	try:
		values = {**read_values(file, prompt), "content_hash": file.content_hash, "prompt_version": version}
	except Exception as exc:  # One unreadable File must not stop the other Files.
		values = {"status": "Failed", "error": str(exc)[:1000]}
	extraction.update(values)
	extraction.save(ignore_permissions=True, ignore_version=False)
	frappe.db.commit()
	return extraction.name


def mark_status(file, status: str):
	"""Set the status of the File's extraction without a version, creating the extraction and its File link."""
	if frappe.db.exists(DOCTYPE, file.name):
		extraction = frappe.get_doc(DOCTYPE, file.name)
		extraction.db_set("status", status, update_modified=False)
	else:
		extraction = frappe.get_doc({
			"doctype": DOCTYPE, "file": file.name, "status": status,
			"attached_to_doctype": file.attached_to_doctype, "attached_to_name": file.attached_to_name,
		})
		extraction.flags.ignore_links = True  # the File may point to a deleted document
		extraction.insert(ignore_permissions=True)
	frappe.db.set_value("File", file.name, "ai_extraction", extraction.name, update_modified=False)
	return extraction


def read_values(file, prompt: str) -> dict:
	"""Call the model; call once more when the answer is not a valid extraction."""
	image = image_data_url(file.name)
	try:
		return result_values(call_extraction(file.name, prompt, image))
	except ValueError:
		return result_values(call_extraction(file.name, prompt, image))


def call_extraction(file_name: str, prompt: str, image: str) -> dict:
	return call_model(TASK, prompt, USER_PROMPT, images=[image], phase=TASK, reference_doctype="File",
		reference_name=file_name, min_output_tokens=OUTPUT_TOKENS)


def image_data_url(file_name: str) -> str:
	"""Return the File image upright, in RGB, at most MAX_IMAGE_SIDE on the long side, as a JPEG data URL."""
	content = frappe.get_doc("File", file_name).get_content(encodings=())
	if not isinstance(content, bytes):
		raise TypeError(_("The File content is not an image"))
	with Image.open(BytesIO(content)) as image:
		upright = ImageOps.exif_transpose(image).convert("RGB")
	upright.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
	buffer = BytesIO()
	upright.save(buffer, "JPEG", quality=JPEG_QUALITY)
	return "data:image/jpeg;base64," + b64encode(buffer.getvalue()).decode()


def result_values(result: dict) -> dict:
	"""Return the extraction field values of a model result; raise ValueError for an invalid answer."""
	data = result.get("data")
	documents = data.get("documents") if isinstance(data, dict) else None
	if not isinstance(documents, list) or not all(isinstance(document, dict) for document in documents):
		raise ValueError(_("The model answer is not a JSON object with a documents list"))

	page = data.get("page") if isinstance(data.get("page"), dict) else {}
	usage = result.get("usage") or {}
	return {
		"status": "Done", "error": None, "extracted_on": now_datetime(),
		"extraction": json.dumps(data, ensure_ascii=False),
		"document_type": ", ".join(str(document["type"]) for document in documents if document.get("type")) or None,
		"language": language_text(page.get("language")),
		"page_quality": page.get("quality"),
		"summary": json.dumps([document.get("summary") for document in documents], ensure_ascii=False),
		"fields_count": count_fields(documents),
		"model": result.get("model"),
		"input_tokens": cint(usage.get("prompt_tokens")),
		"output_tokens": cint(usage.get("completion_tokens")),
		"cache_read_tokens": cache_read_tokens(result.get("response")),
		"cost_usd": flt(usage.get("cost")),
		"latency_ms": cint(result.get("latency_ms")),
	}


def language_text(language) -> str | None:
	if isinstance(language, list):
		names = [str(item.get("name") or item.get("code")) for item in language if isinstance(item, dict)]
		return ", ".join(name for name in names if name not in ("", "None")) or None
	return str(language) if language else None


def count_fields(documents: list[dict]) -> int:
	"""Count the field objects and table cells of all documents."""
	count = 0
	for document in documents:
		for section in dicts(document.get("sections")):
			count += len(dicts(section.get("fields")))
			table = section.get("table") if isinstance(section.get("table"), dict) else {}
			count += sum(len(dicts(row.get("cells"))) for row in dicts(table.get("rows")))
	return count


def dicts(value) -> list[dict]:
	return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def cache_read_tokens(response) -> int:
	"""Read the cached prompt tokens of an Anthropic or OpenAI-style answer."""
	usage = (response or {}).get("usage") or {}
	details = usage.get("prompt_tokens_details") or {}
	return cint(usage.get("cache_read_input_tokens") or details.get("cached_tokens"))


def enqueue_extraction(file_name: str, force: bool = False) -> bool:
	"""Queue one image File for extraction in its own job; return False when it is not queued."""
	job_id = f"file-ai-extraction::{file_name}"
	file = frappe.db.get_value("File", file_name, FILE_FIELDS, as_dict=True)
	if not file or not is_image(file) or is_job_enqueued(job_id):
		return False

	mark_status(file, "Queued")
	frappe.enqueue("frappe_tools.file_data.ai_extraction.extract_file", queue="long", timeout=JOB_TIMEOUT,
		job_id=job_id, enqueue_after_commit=True, file_name=file_name, force=force)
	return True


@frappe.whitelist(methods=["POST"])
def reprocess(file_name: str) -> str:
	frappe.only_for("System Manager")
	if enqueue_extraction(file_name, force=True):
		return _("AI extraction is queued")
	return _("AI extraction is not queued: the File is not an image, or it is already queued")


@frappe.whitelist(methods=["POST"])
def enqueue_bulk(limit: int = 1000, attached_to_doctype: str | None = None) -> int:
	"""Queue the oldest image Files that have no extraction, each in its own job; return the count."""
	frappe.only_for("System Manager")
	file, extraction = DocType("File"), DocType(DOCTYPE)
	name = Lower(Coalesce(file.file_name, file.file_url))
	query = (
		frappe.qb.from_(file).left_join(extraction).on(extraction.file == file.name).select(file.name)
		.where(extraction.name.isnull() & (file.is_folder == 0) & (IfNull(file.file_size, 0) >= BULK_MIN_BYTES))
		.where(Criterion.any([name.like(f"%{extension}") for extension in readable_extensions()]))
		.where((IfNull(file.attached_to_doctype, "") != "Sales Invoice") | (IfNull(file.attached_to_field, "") != "qrcode_image"))
		.orderby(file.creation).limit(cint(limit))
	)
	if attached_to_doctype:
		query = query.where(file.attached_to_doctype == attached_to_doctype)
	return sum(enqueue_extraction(row[0]) for row in query.run())


@frappe.whitelist()
def get_file_extraction(file: str) -> dict | None:
	"""Return the extraction of a File to a user who can read the File."""
	if not frappe.has_permission("File", "read", doc=file):
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	if not frappe.db.exists(DOCTYPE, file):
		return None
	return frappe.get_doc(DOCTYPE, file).as_dict()


def on_file_update(doc, method=None) -> None:
	"""Re-extract a File whose content changed; never fail the File save."""
	try:
		if doc.has_value_changed("content_hash") and frappe.db.exists(DOCTYPE, doc.name):
			enqueue_extraction(doc.name)
	except Exception:
		frappe.log_error(f"File AI Extraction: could not queue {doc.name}")


def on_file_trash(doc, method=None) -> None:
	if frappe.db.exists(DOCTYPE, doc.name):
		frappe.delete_doc(DOCTYPE, doc.name, ignore_permissions=True, force=True)
