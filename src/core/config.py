from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
	"""Runtime settings for DocInsights backend.

	All settings are loaded from environment variables to keep deployment simple.
	"""

	storage_mode: str
	local_storage_root: str

	azure_storage_connection_string: str | None
	azure_storage_container: str

	azure_docintelligence_endpoint: str | None
	azure_docintelligence_key: str | None
	azure_docintelligence_api_version: str
	azure_docintelligence_model_id: str


def get_settings() -> Settings:
	storage_mode = os.getenv("DOCINSIGHTS_STORAGE_MODE", "azure").strip().lower()
	local_storage_root = os.getenv("DOCINSIGHTS_LOCAL_STORAGE_ROOT", "output").strip()

	azure_storage_connection_string = os.getenv("AZURE_STORAGE_CONNECTION_STRING") or os.getenv(
		"AzureWebJobsStorage"
	)
	azure_storage_container = os.getenv("AZURE_STORAGE_CONTAINER", "docinsights")

	azure_docintelligence_endpoint = os.getenv("AZURE_DOCINTELLIGENCE_ENDPOINT")
	azure_docintelligence_key = os.getenv("AZURE_DOCINTELLIGENCE_KEY")
	azure_docintelligence_api_version = os.getenv(
		"AZURE_DOCINTELLIGENCE_API_VERSION", "2024-11-30"
	).strip()
	azure_docintelligence_model_id = os.getenv(
		"AZURE_DOCINTELLIGENCE_MODEL_ID", "prebuilt-invoice"
	).strip()

	return Settings(
		storage_mode=storage_mode,
		local_storage_root=local_storage_root,
		azure_storage_connection_string=azure_storage_connection_string,
		azure_storage_container=azure_storage_container,
		azure_docintelligence_endpoint=azure_docintelligence_endpoint,
		azure_docintelligence_key=azure_docintelligence_key,
		azure_docintelligence_api_version=azure_docintelligence_api_version,
		azure_docintelligence_model_id=azure_docintelligence_model_id,
	)

