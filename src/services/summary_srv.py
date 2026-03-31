from __future__ import annotations

import os
import json
from typing import Any, Mapping, Sequence

from core.config import Settings, get_settings
from core.exceptions import ConflictError, DependencyError, NotFoundError, ServiceError, UnprocessableError, ValidationError
from services.document_srv import DocumentService
from utils.id_generator import new_summary_job_id
from utils.storage import AzureBlobStorage, LocalFileStorage, Storage, utc_now_iso


def _get_storage(settings: Settings) -> Storage:
	mode = (settings.storage_mode or "").lower()
	if mode == "local" or not settings.azure_storage_connection_string:
		return LocalFileStorage(settings.local_storage_root)
	return AzureBlobStorage(settings.azure_storage_connection_string, settings.azure_storage_container)


def _invoice_artifact_blob(tenant_id: str, document_id: str) -> str:
	return f"{tenant_id}/{document_id}/artifacts/invoice.json"


def _artifact_prefix(tenant_id: str, document_id: str) -> str:
	return f"{tenant_id}/{document_id}/artifacts/"


def _summary_job_blob(summary_job_id: str) -> str:
	return f"summaries/{summary_job_id}.json"


def _summary_output_blob(summary_job_id: str) -> str:
	return f"summaries/{summary_job_id}/summaries.json"


def _download_url(summary_job_id: str) -> str:
	return f"/exports/summary/{summary_job_id}/download"



def _env(name: str, default: str | None = None) -> str | None:
	v = os.getenv(name)
	if v is None:
		return default
	v = v.strip()
	return v if v else default


def _truncate_text(text: str, *, max_chars: int) -> str:
	if max_chars <= 0:
		return ""
	if len(text) <= max_chars:
		return text
	return text[:max_chars] + "\n...<truncated>"


def _json_dumps_safe(obj: Any, *, max_chars: int) -> str:
	try:
		text = json.dumps(obj, ensure_ascii=False, indent=2)
	except Exception:
		text = json.dumps({"unserializable": True, "type": str(type(obj))}, ensure_ascii=False, indent=2)
	return _truncate_text(text, max_chars=max_chars)


def _openai_chat_completion(*, messages: list[dict[str, str]], temperature: float = 0.2) -> str:
	"""Call OpenAI or Azure OpenAI using env-based credentials.

	Supports:
	- Azure OpenAI: AZURE_OPENAI_ENDPOINT, AZURE_OPENAI_API_KEY, AZURE_OPENAI_DEPLOYMENT, AZURE_OPENAI_API_VERSION
	- OpenAI: OPENAI_API_KEY, OPENAI_MODEL
	"""

	azure_endpoint = _env("AZURE_OPENAI_ENDPOINT")
	azure_key = _env("AZURE_OPENAI_API_KEY")
	azure_deployment = _env("AZURE_OPENAI_DEPLOYMENT")
	azure_api_version = _env("AZURE_OPENAI_API_VERSION", "2024-02-15-preview")

	openai_key = _env("OPENAI_API_KEY")
	openai_model = _env("OPENAI_MODEL")

	# NOTE: OpenAI SDK handles retries/timeouts internally; we keep a simple env-configured timeout.
	timeout_s = float(_env("DOCINSIGHTS_OPENAI_TIMEOUT_SECONDS", "60") or "60")

	try:
		from openai import AzureOpenAI, OpenAI
	except Exception as exc:
		raise DependencyError(
			"OpenAI SDK not installed. Add 'openai' to requirements.txt",
			retryable=False,
		) from exc

	try:
		if azure_endpoint and azure_key and azure_deployment:
			client = AzureOpenAI(
				azure_endpoint=azure_endpoint,
				api_key=azure_key,
				api_version=azure_api_version,
				timeout=timeout_s,
			)
			resp = client.chat.completions.create(
				model=azure_deployment,
				messages=messages,
				temperature=temperature,
			)
			content = resp.choices[0].message.content
			return str(content or "")

		if openai_key and openai_model:
			client = OpenAI(api_key=openai_key, timeout=timeout_s)
			resp = client.chat.completions.create(
				model=openai_model,
				messages=messages,
				temperature=temperature,
			)
			content = resp.choices[0].message.content
			return str(content or "")
	except DependencyError:
		raise
	except Exception as exc:
		raise DependencyError(
			"OpenAI request failed",
			retryable=True,
			details={"error": str(exc)},
		) from exc

	raise DependencyError(
		"OpenAI credentials not configured",
		retryable=False,
		details={
			"required": [
				"AZURE_OPENAI_ENDPOINT + AZURE_OPENAI_API_KEY + AZURE_OPENAI_DEPLOYMENT (+ AZURE_OPENAI_API_VERSION)",
				"OR OPENAI_API_KEY + OPENAI_MODEL",
			]
		},
	)


class SummaryService:
	"""Implements Summaries API as per OpenAPI spec.

	This implementation is synchronous (job completes during request) and produces
	a simple deterministic summary from extracted page text inside invoice.json.
	"""

	def __init__(
		self,
		settings: Settings | None = None,
		*,
		storage: Storage | None = None,
		documents: DocumentService | None = None,
	) -> None:
		self._settings = settings or get_settings()
		self._storage = storage or _get_storage(self._settings)
		self._documents = documents or DocumentService(self._settings, storage=self._storage)

	def create_summary_job(
		self,
		*,
		tenant_id: str,
		document_ids: Sequence[str],
		style: str | None = None,
		destination: Mapping[str, Any] | None = None,
	) -> dict:
		if not document_ids:
			raise ValidationError("documentIds must not be empty")

		summary_job_id = new_summary_job_id()
		job: dict[str, Any] = {
			"summaryJobId": summary_job_id,
			"status": "RUNNING",
			"createdAt": utc_now_iso(),
			"documentIds": list(document_ids),
		}
		if style:
			job["style"] = str(style)
		if destination:
			job["destination"] = dict(destination)

		self._store_job(job)

		try:
			summaries: list[dict[str, Any]] = []

			for doc_id in document_ids:
				try:
					meta = self._documents.get_document(tenant_id=tenant_id, document_id=doc_id)
				except NotFoundError as exc:
					raise UnprocessableError(f"Invalid documentId: {doc_id}") from exc

				if meta.get("status") != "INGESTED":
					raise ConflictError(f"Document not ingested: {doc_id}")

				artifact_json = self._load_all_artifact_json(tenant_id=tenant_id, document_id=doc_id)
				if not artifact_json:
					raise ConflictError(f"No JSON artifacts found for: {doc_id}")

				max_context_chars = int(_env("DOCINSIGHTS_SUMMARY_MAX_CONTEXT_CHARS", "120000") or "120000")
				per_artifact_limit = max(1000, int(max_context_chars / max(1, len(artifact_json))))

				artifacts_for_prompt: dict[str, str] = {
					name: _json_dumps_safe(obj, max_chars=per_artifact_limit) for name, obj in artifact_json.items()
				}

				system = (
					"You are a careful assistant that summarizes commercial documents (invoices, purchase orders, placement memorandums). "
					"Use ONLY the provided JSON artifact context. If a field is missing, say 'unknown'."
				)
				user = (
					"Summarize the commercial document for downstream business users.\n\n"
					"Return STRICT JSON (no markdown) with keys:\n"
					"- summary: string (2-6 sentences)\n"
					"- keyFields: object (supplier, buyer, documentDate, currency, totalAmount, taxAmount, invoiceNumber, purchaseOrderNumber)\n"
					"- lineItems: array of up to 10 items (description, quantity, unitPrice, amount) if present\n"
					"- notes: array of strings for ambiguities/assumptions\n\n"
					f"style={style or 'default'}\n\n"
					f"documentId={doc_id}\n\n"
					"JSON ARTIFACTS (each value may be truncated):\n" + json.dumps(artifacts_for_prompt, ensure_ascii=False, indent=2)
				)

				completion = _openai_chat_completion(messages=[{"role": "system", "content": system}, {"role": "user", "content": user}])
				parsed: Any
				try:
					parsed = json.loads(completion)
				except Exception:
					parsed = {"summary": str(completion).strip(), "keyFields": {}, "lineItems": [], "notes": ["model_output_not_json"]}

				summaries.append(
					{
						"documentId": doc_id,
						"style": style or "default",
						"model": "openai",
						"result": parsed,
					}
				)

			output_bytes = json.dumps({"summaries": summaries}, ensure_ascii=False, indent=2).encode("utf-8")
			self._storage.upload_bytes(
				blob_name=_summary_output_blob(summary_job_id),
				data=output_bytes,
				content_type="application/json",
				overwrite=True,
			)

			job["status"] = "COMPLETED"
			job["completedAt"] = utc_now_iso()
			job["output"] = {
				"fileName": "summaries.json",
				"contentType": "application/json",
				"url": _download_url(summary_job_id),
			}
			self._store_job(job)
			return job
		except ServiceError:
			job["status"] = "FAILED"
			job["completedAt"] = utc_now_iso()
			self._store_job(job)
			raise
		except Exception as exc:
			job["status"] = "FAILED"
			job["completedAt"] = utc_now_iso()
			job["error"] = {"code": "summary_failed", "message": str(exc)}
			self._store_job(job)
			raise ServiceError("Summary failed", status_code=500, details={"error": str(exc)}) from exc

	def get_summary_job(self, *, summary_job_id: str) -> dict:
		raw = self._storage.download_bytes(blob_name=_summary_job_blob(summary_job_id))
		return json.loads(raw.decode("utf-8"))

	def download_summary(self, *, summary_job_id: str, prefer_signed_url: bool = True) -> dict:
		job = self.get_summary_job(summary_job_id=summary_job_id)
		if job.get("status") != "COMPLETED":
			raise ConflictError("Summary not completed")

		blob_name = _summary_output_blob(summary_job_id)
		url = self._storage.get_download_url(blob_name=blob_name) if prefer_signed_url else None
		if url:
			return {
				"downloadType": "url",
				"url": url,
				"contentType": "application/json",
				"fileName": "summaries.json",
			}

		content = self._storage.download_bytes(blob_name=blob_name)
		return {
			"downloadType": "bytes",
			"content": content,
			"contentType": "application/json",
			"fileName": "summaries.json",
		}

	def _store_job(self, job: Mapping[str, Any]) -> None:
		self._storage.upload_bytes(
			blob_name=_summary_job_blob(str(job["summaryJobId"])),
			data=json.dumps(dict(job), ensure_ascii=False, indent=2).encode("utf-8"),
			content_type="application/json",
			overwrite=True,
		)

	def _load_invoice_json(self, *, tenant_id: str, document_id: str) -> Mapping[str, Any]:
		raw = self._storage.download_bytes(blob_name=_invoice_artifact_blob(tenant_id, document_id))
		return json.loads(raw.decode("utf-8"))

	def _load_all_artifact_json(self, *, tenant_id: str, document_id: str) -> dict[str, Any]:
		prefix = _artifact_prefix(tenant_id, document_id)
		blobs = self._storage.list(prefix=prefix)
		json_blobs = [b.name for b in blobs if isinstance(b.name, str) and b.name.lower().endswith(".json")]
		artifacts: dict[str, Any] = {}
		for blob_name in sorted(json_blobs):
			name = blob_name.split("/")[-1]
			try:
				raw = self._storage.download_bytes(blob_name=blob_name)
				artifacts[name] = json.loads(raw.decode("utf-8"))
			except Exception as exc:
				artifacts[name] = {"_error": str(exc)}
		return artifacts


__all__ = ["SummaryService"]
