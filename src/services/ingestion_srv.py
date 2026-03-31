from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from core.config import Settings, get_settings
from core.exceptions import ConflictError, NotFoundError, ServiceError, UnprocessableError
from services.azure_doc_insight_srv import AzureDocInsightService
from utils.id_generator import new_process_job_id
from utils.storage import AzureBlobStorage, LocalFileStorage, Storage, utc_now_iso


def _iso_now() -> str:
	return utc_now_iso()


def _get_storage(settings: Settings) -> Storage:
	mode = (settings.storage_mode or "").lower()
	if mode == "local" or not settings.azure_storage_connection_string:
		return LocalFileStorage(settings.local_storage_root)
	return AzureBlobStorage(settings.azure_storage_connection_string, settings.azure_storage_container)


def _doc_meta_blob(tenant_id: str, document_id: str) -> str:
	return f"{tenant_id}/{document_id}/document.json"


def _artifact_blob(tenant_id: str, document_id: str, artifact_name: str) -> str:
	return f"{tenant_id}/{document_id}/artifacts/{artifact_name}"


def _original_pdf_blob(tenant_id: str, document_id: str) -> str:
	return f"{tenant_id}/{document_id}/original.pdf"


def _process_job_blob(process_job_id: str) -> str:
	return f"process/{process_job_id}.json"


class IngestionService:
	def __init__(
		self,
		settings: Settings | None = None,
		*,
		storage: Storage | None = None,
		azure_doc: AzureDocInsightService | None = None,
	) -> None:
		self._settings = settings or get_settings()
		self._storage = storage or _get_storage(self._settings)
		self._azure: AzureDocInsightService | None = azure_doc

	def _get_azure(self) -> AzureDocInsightService:
		if self._azure is None:
			print("Initializing AzureDocInsightService in IngestionService with settings:", self._settings)
			self._azure = AzureDocInsightService(self._settings)
		return self._azure

	def process_document(
		self,
		*,
		tenant_id: str,
		document_id: str,
		force_reprocess: bool = False,
		pipeline_version: str | None = None,
		options: dict[str, Any] | None = None,
	) -> dict:
		meta = self._load_document_meta(tenant_id=tenant_id, document_id=document_id)
		status = meta.get("status")
		if status == "PROCESSING" and not force_reprocess:
			raise ConflictError("Document is already processing")
		if status == "INGESTED" and not force_reprocess:
			raise ConflictError("Document is already ingested")
		if not self._storage.exists(blob_name=_original_pdf_blob(tenant_id, document_id)):
			raise UnprocessableError("Original PDF not found for document")

		process_job_id = new_process_job_id()
		job = {
			"processJobId": process_job_id,
			"documentId": document_id,
			"status": "RUNNING",
			"createdAt": _iso_now(),
			"startedAt": _iso_now(),
			"pipelineVersion": pipeline_version,
			"options": options or {},
		}
		self._store_process_job(job)

		meta["status"] = "PROCESSING"
		self._store_document_meta(tenant_id=tenant_id, document_id=document_id, meta=meta)

		try:
			pdf_bytes = self._storage.download_bytes(blob_name=_original_pdf_blob(tenant_id, document_id))
			azure = self._get_azure()
			print("***Starting Azure Doc Insight analysis for document:", document_id)
			print("***PDF size (bytes):", len(pdf_bytes), "filename:", meta.get("filename"))
			analysis_payload = azure.analyze_invoice(pdf_bytes=pdf_bytes, filename=meta.get("filename"))
			print("***Azure Doc Insight analysis payload:", analysis_payload)
			artifacts = azure.build_invoice_artifacts(analysis_payload=analysis_payload)

			self._storage.upload_bytes(
				blob_name=_artifact_blob(tenant_id, document_id, "invoice.json"),
				data=artifacts.invoice_json,
				content_type=artifacts.invoice_json_content_type,
				overwrite=True,
			)
			if artifacts.tables_csv:
				self._storage.upload_bytes(
					blob_name=_artifact_blob(tenant_id, document_id, "tables.csv"),
					data=artifacts.tables_csv,
					content_type=artifacts.tables_csv_content_type,
					overwrite=True,
				)

			# Update document metadata
			analyze_result = (analysis_payload.get("analyzeResult") or {})
			pages = analyze_result.get("pages") or []
			meta["status"] = "INGESTED"
			meta["ingestedAt"] = _iso_now()
			meta["pageCount"] = len(pages)
			meta["pages"] = [{"pageNumber": i + 1} for i in range(len(pages))]
			meta.pop("error", None)
			self._store_document_meta(tenant_id=tenant_id, document_id=document_id, meta=meta)

			job["status"] = "SUCCEEDED"
			job["completedAt"] = _iso_now()
			job["result"] = {
				"documentStatus": meta["status"],
				"artifacts": self._list_artifacts(tenant_id=tenant_id, document_id=document_id),
			}
			self._store_process_job(job)
			return job
		except ServiceError:
			meta["status"] = "FAILED"
			meta["error"] = {
				"code": "ingestion_failed",
				"message": "Ingestion failed",
				"retryable": True,
			}
			self._store_document_meta(tenant_id=tenant_id, document_id=document_id, meta=meta)

			job["status"] = "FAILED"
			job["completedAt"] = _iso_now()
			job["error"] = {"code": "ingestion_failed", "message": "Ingestion failed"}
			self._store_process_job(job)
			raise
		except Exception as exc:
			meta["status"] = "FAILED"
			meta["error"] = {
				"code": "ingestion_failed",
				"message": str(exc),
				"retryable": True,
			}
			self._store_document_meta(tenant_id=tenant_id, document_id=document_id, meta=meta)

			job["status"] = "FAILED"
			job["completedAt"] = _iso_now()
			job["error"] = {"code": "ingestion_failed", "message": str(exc)}
			self._store_process_job(job)
			raise ServiceError("Ingestion failed", status_code=500, details={"error": str(exc)}) from exc

	def get_process_job(self, *, process_job_id: str) -> dict:
		blob_name = _process_job_blob(process_job_id)
		raw = self._storage.download_bytes(blob_name=blob_name)
		return json.loads(raw.decode("utf-8"))

	def _load_document_meta(self, *, tenant_id: str, document_id: str) -> dict:
		blob = _doc_meta_blob(tenant_id, document_id)
		if not self._storage.exists(blob_name=blob):
			raise NotFoundError("Document not found")
		raw = self._storage.download_bytes(blob_name=blob)
		return json.loads(raw.decode("utf-8"))

	def _store_document_meta(self, *, tenant_id: str, document_id: str, meta: dict) -> None:
		self._storage.upload_bytes(
			blob_name=_doc_meta_blob(tenant_id, document_id),
			data=json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"),
			content_type="application/json",
			overwrite=True,
		)

	def _store_process_job(self, job: dict) -> None:
		self._storage.upload_bytes(
			blob_name=_process_job_blob(job["processJobId"]),
			data=json.dumps(job, ensure_ascii=False, indent=2).encode("utf-8"),
			content_type="application/json",
			overwrite=True,
		)

	def _list_artifacts(self, *, tenant_id: str, document_id: str) -> list[dict]:
		prefix = f"{tenant_id}/{document_id}/artifacts/"
		blobs = self._storage.list(prefix=prefix)
		artifacts: list[dict] = []
		for blob in blobs:
			name = blob.name.split("/")[-1]
			url = self._storage.get_download_url(blob_name=blob.name)
			artifacts.append(
				{
					"name": name,
					"sizeBytes": blob.size_bytes,
					"url": url,
					"createdAt": blob.last_modified,
				}
			)
		return artifacts

