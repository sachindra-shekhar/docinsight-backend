from __future__ import annotations

import io
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from core.exceptions import DependencyError, NotFoundError


def utc_now_iso() -> str:
	return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class BlobItem:
	name: str
	size_bytes: int | None = None
	content_type: str | None = None
	last_modified: str | None = None


class Storage:
	def upload_bytes(
		self,
		*,
		blob_name: str,
		data: bytes,
		content_type: str | None = None,
		overwrite: bool = True,
	) -> None:
		raise NotImplementedError

	def download_bytes(self, *, blob_name: str) -> bytes:
		raise NotImplementedError

	def exists(self, *, blob_name: str) -> bool:
		raise NotImplementedError

	def list(self, *, prefix: str) -> list[BlobItem]:
		raise NotImplementedError

	def get_download_url(self, *, blob_name: str, expires_in_seconds: int = 3600) -> str | None:
		return None


class LocalFileStorage(Storage):
	def __init__(self, root_dir: str) -> None:
		self._root = Path(root_dir)
		self._root.mkdir(parents=True, exist_ok=True)

	def _path(self, blob_name: str) -> Path:
		safe = blob_name.replace("\\", "/").lstrip("/")
		return self._root / safe

	def upload_bytes(
		self,
		*,
		blob_name: str,
		data: bytes,
		content_type: str | None = None,
		overwrite: bool = True,
	) -> None:
		path = self._path(blob_name)
		path.parent.mkdir(parents=True, exist_ok=True)
		if path.exists() and not overwrite:
			raise DependencyError(f"Blob already exists: {blob_name}")
		path.write_bytes(data)

	def download_bytes(self, *, blob_name: str) -> bytes:
		path = self._path(blob_name)
		if not path.exists():
			raise NotFoundError(f"Blob not found: {blob_name}")
		return path.read_bytes()

	def exists(self, *, blob_name: str) -> bool:
		return self._path(blob_name).exists()

	def list(self, *, prefix: str) -> list[BlobItem]:
		base = self._path(prefix)
		if not base.exists():
			return []
		items: list[BlobItem] = []
		if base.is_file():
			rel = str(base.relative_to(self._root)).replace("\\", "/")
			items.append(BlobItem(name=rel, size_bytes=base.stat().st_size))
			return items
		for file in base.rglob("*"):
			if file.is_file():
				rel = str(file.relative_to(self._root)).replace("\\", "/")
				items.append(BlobItem(name=rel, size_bytes=file.stat().st_size))
		return items


class AzureBlobStorage(Storage):
	def __init__(self, connection_string: str, container: str) -> None:
		try:
			from azure.storage.blob import BlobServiceClient
		except Exception as exc:  # pragma: no cover
			raise DependencyError(
				"Azure Blob SDK not installed. Add 'azure-storage-blob' to requirements.txt",
				retryable=False,
			) from exc

		self._service = BlobServiceClient.from_connection_string(connection_string)
		self._container_name = container
		self._container = self._service.get_container_client(container)
		try:
			self._container.create_container()
		except Exception:
			pass

	def upload_bytes(
		self,
		*,
		blob_name: str,
		data: bytes,
		content_type: str | None = None,
		overwrite: bool = True,
	) -> None:
		from azure.storage.blob import ContentSettings

		blob = self._container.get_blob_client(blob_name)
		settings = ContentSettings(content_type=content_type) if content_type else None
		blob.upload_blob(data, overwrite=overwrite, content_settings=settings)

	def download_bytes(self, *, blob_name: str) -> bytes:
		blob = self._container.get_blob_client(blob_name)
		try:
			stream = blob.download_blob()
			return stream.readall()
		except Exception as exc:
			raise NotFoundError(f"Blob not found: {blob_name}") from exc

	def exists(self, *, blob_name: str) -> bool:
		blob = self._container.get_blob_client(blob_name)
		try:
			blob.get_blob_properties()
			return True
		except Exception:
			return False

	def list(self, *, prefix: str) -> list[BlobItem]:
		items: list[BlobItem] = []
		for blob in self._container.list_blobs(name_starts_with=prefix):
			last_modified = None
			try:
				if getattr(blob, "last_modified", None):
					last_modified = (
						blob.last_modified.replace(tzinfo=timezone.utc)
						.replace(microsecond=0)
						.isoformat()
						.replace("+00:00", "Z")
					)
			except Exception:
				last_modified = None
			items.append(
				BlobItem(
					name=blob.name,
					size_bytes=getattr(blob, "size", None),
					last_modified=last_modified,
				)
			)
		return items

	def get_download_url(self, *, blob_name: str, expires_in_seconds: int = 3600) -> str | None:
		try:
			from azure.storage.blob import generate_blob_sas, BlobSasPermissions
		except Exception:
			return None

		try:
			account_name = self._service.account_name
			credential = getattr(self._service, "credential", None)
			account_key = getattr(credential, "account_key", None)
			if not account_name or not account_key:
				return None
			sas = generate_blob_sas(
				account_name=account_name,
				container_name=self._container_name,
				blob_name=blob_name,
				account_key=account_key,
				permission=BlobSasPermissions(read=True),
				expiry=datetime.now(timezone.utc) + timedelta(seconds=expires_in_seconds),
			)
			blob = self._container.get_blob_client(blob_name)
			return f"{blob.url}?{sas}"
		except Exception:
			return None

