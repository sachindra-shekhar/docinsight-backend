from __future__ import annotations

import hashlib
import json
import mimetypes
from typing import Any

from core.config import Settings, get_settings
from core.exceptions import NotFoundError, ValidationError
from utils.id_generator import new_document_id
from utils.storage import AzureBlobStorage, LocalFileStorage, Storage, utc_now_iso


def _get_storage(settings: Settings) -> Storage:
	mode = (settings.storage_mode or "").lower()
	if mode == "local" or not settings.azure_storage_connection_string:
		return LocalFileStorage(settings.local_storage_root)
	return AzureBlobStorage(settings.azure_storage_connection_string, settings.azure_storage_container)


def _doc_prefix(tenant_id: str, document_id: str) -> str:
	return f"{tenant_id}/{document_id}"


def _original_pdf_blob(tenant_id: str, document_id: str) -> str:
	return f"{_doc_prefix(tenant_id, document_id)}/original.pdf"


def _doc_meta_blob(tenant_id: str, document_id: str) -> str:
	return f"{_doc_prefix(tenant_id, document_id)}/document.json"


def _artifact_prefix(tenant_id: str, document_id: str) -> str:
	return f"{_doc_prefix(tenant_id, document_id)}/artifacts/"


def _artifact_blob(tenant_id: str, document_id: str, artifact_name: str) -> str:
	return f"{_artifact_prefix(tenant_id, document_id)}{artifact_name}"


class DocumentService:
	def __init__(self, settings: Settings | None = None, *, storage: Storage | None = None) -> None:
		self._settings = settings or get_settings()
		self._storage = storage or _get_storage(self._settings)

	def upload_document(
		self,
		*,
		tenant_id: str,
		filename: str,
		pdf_bytes: bytes,
	) -> dict:
		_validate_pdf(filename=filename, pdf_bytes=pdf_bytes)
		document_id = new_document_id()
		checksum = _sha256_checksum(pdf_bytes)

		original_blob = _original_pdf_blob(tenant_id, document_id)
		self._storage.upload_bytes(
			blob_name=original_blob,
			data=pdf_bytes,
			content_type="application/pdf",
			overwrite=True,
		)

		meta: dict[str, Any] = {
			"documentId": document_id,
			"status": "UPLOADED",
			"filename": filename,
			"checksum": checksum,
			"tenantId": tenant_id,
			"uploadedAt": utc_now_iso(),
			"originalBlobPath": original_blob,
		}
		self._store_document_meta(tenant_id=tenant_id, document_id=document_id, meta=meta)
		return meta

	def get_document(self, *, tenant_id: str, document_id: str) -> dict:
		return self._load_document_meta(tenant_id=tenant_id, document_id=document_id)

	def list_artifacts(self, *, tenant_id: str, document_id: str) -> dict:
		self._ensure_document_exists(tenant_id=tenant_id, document_id=document_id)
		prefix = _artifact_prefix(tenant_id, document_id)
		blobs = self._storage.list(prefix=prefix)
		artifacts: list[dict] = []
		for blob in blobs:
			name = blob.name.split("/")[-1]
			artifacts.append(
				{
					"name": name,
					"contentType": _guess_content_type(name),
					"sizeBytes": blob.size_bytes,
					"url": self._storage.get_download_url(blob_name=blob.name),
					"createdAt": blob.last_modified,
				}
			)
		return {"documentId": document_id, "artifacts": artifacts}

	def download_artifact(
		self,
		*,
		tenant_id: str,
		document_id: str,
		artifact_name: str,
		prefer_signed_url: bool = True,
	) -> dict:
		self._ensure_document_exists(tenant_id=tenant_id, document_id=document_id)
		blob_name = _artifact_blob(tenant_id, document_id, artifact_name)

		url = self._storage.get_download_url(blob_name=blob_name) if prefer_signed_url else None
		if url:
			return {
				"downloadType": "url",
				"url": url,
				"contentType": _guess_content_type(artifact_name),
				"fileName": artifact_name,
			}

		content = self._storage.download_bytes(blob_name=blob_name)
		return {
			"downloadType": "bytes",
			"content": content,
			"contentType": _guess_content_type(artifact_name),
			"fileName": artifact_name,
		}

	def _ensure_document_exists(self, *, tenant_id: str, document_id: str) -> None:
		if not self._storage.exists(blob_name=_doc_meta_blob(tenant_id, document_id)):
			raise NotFoundError("Document not found")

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


def _sha256_checksum(data: bytes) -> str:
	return "sha256:" + hashlib.sha256(data).hexdigest()


def _validate_pdf(*, filename: str, pdf_bytes: bytes) -> None:
	if not pdf_bytes:
		raise ValidationError("Empty file")
	if not (pdf_bytes.startswith(b"%PDF-") or filename.lower().endswith(".pdf")):
		raise ValidationError("Only PDF files are supported")


def _guess_content_type(name: str) -> str:
	if name.endswith(".json"):
		return "application/json"
	if name.endswith(".csv"):
		return "text/csv"
	if name.endswith(".zip"):
		return "application/zip"
	guessed, _ = mimetypes.guess_type(name)
	return guessed or "application/octet-stream"

