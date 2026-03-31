from __future__ import annotations

import csv
import json
import time
from dataclasses import dataclass
from io import StringIO

import requests

from core.config import Settings, get_settings
from core.exceptions import DependencyError, ValidationError


@dataclass(frozen=True)
class InvoiceAnalysisArtifacts:
	invoice_json: bytes
	invoice_json_content_type: str
	tables_csv: bytes | None
	tables_csv_content_type: str | None


class AzureDocInsightService:
	"""Client for Azure Document Intelligence (Doc Insights) prebuilt models."""

	def __init__(self, settings: Settings | None = None, *, session: requests.Session | None = None) -> None:
		self._settings = settings or get_settings()
		self._session = session or requests.Session()

		if not self._settings.azure_docintelligence_endpoint or not self._settings.azure_docintelligence_key:
			print(self._settings)
			raise DependencyError(
				"Azure Document Intelligence is not configured.. Set AZURE_DOCINTELLIGENCE_ENDPOINT and AZURE_DOCINTELLIGENCE_KEY",
				retryable=False,
			)

	def analyze_invoice(self, *, pdf_bytes: bytes, filename: str | None = None) -> dict:
		if not pdf_bytes:
			raise ValidationError("Empty PDF payload")

		endpoint = self._settings.azure_docintelligence_endpoint.rstrip("/")
		api_version = self._settings.azure_docintelligence_api_version
		model_id = self._settings.azure_docintelligence_model_id

		# REST API: POST analyze, poll Operation-Location.
		#url = f"{endpoint}/formrecognizer/documentModels/{model_id}:analyze"
		url = f"{endpoint}/documentintelligence/documentModels/{model_id}:analyze"
		headers = {
			"Ocp-Apim-Subscription-Key": self._settings.azure_docintelligence_key,
			"Content-Type": "application/pdf",
		}
		params = {"api-version": api_version}

		print("***Sending request to Azure Doc Insight analyze endpoint:", url)
		print("***Request headers:", headers)
		print("***Request params:", params)
		print("***PDF size (bytes):", len(pdf_bytes), "filename:", filename)

		resp = self._session.post(url, params=params, headers=headers, data=pdf_bytes, timeout=60)
		if resp.status_code not in (202,):
			raise DependencyError(
				f"Azure Doc Intelligence analyze failed: HTTP {resp.status_code}",
				details={"response": _safe_json(resp)},
				retryable=resp.status_code >= 500,
			)

		operation_location = resp.headers.get("operation-location") or resp.headers.get("Operation-Location")
		if not operation_location:
			raise DependencyError(
				"Azure Doc Intelligence did not return Operation-Location header",
				retryable=True,
			)

		# Poll
		poll_headers = {"Ocp-Apim-Subscription-Key": self._settings.azure_docintelligence_key}
		deadline = time.time() + 120  # seconds
		delay = 0.8
		while True:
			if time.time() > deadline:
				raise DependencyError(
					"Azure Doc Intelligence analysis timed out",
					retryable=True,
					details={"operationLocation": operation_location, "filename": filename},
				)
			poll = self._session.get(operation_location, headers=poll_headers, timeout=30)
			if poll.status_code != 200:
				raise DependencyError(
					f"Azure Doc Intelligence poll failed: HTTP {poll.status_code}",
					details={"response": _safe_json(poll)},
					retryable=poll.status_code >= 500,
				)
			payload = poll.json()
			status = (payload.get("status") or "").lower()
			if status in ("succeeded", "failed"):
				if status == "failed":
					raise DependencyError(
						"Azure Doc Intelligence analysis failed",
						retryable=False,
						details={"result": payload},
					)
				return payload
			time.sleep(delay)
			delay = min(delay * 1.4, 3.0)

	def build_invoice_artifacts(self, *, analysis_payload: dict) -> InvoiceAnalysisArtifacts:
		# Store the full analysis payload for traceability.
		invoice_json = json.dumps(analysis_payload, ensure_ascii=False, indent=2).encode("utf-8")
		tables_csv = self._tables_to_csv_bytes(analysis_payload)
		return InvoiceAnalysisArtifacts(
			invoice_json=invoice_json,
			invoice_json_content_type="application/json",
			tables_csv=tables_csv,
			tables_csv_content_type="text/csv" if tables_csv else None,
		)

	def _tables_to_csv_bytes(self, analysis_payload: dict) -> bytes | None:
		analyze_result = analysis_payload.get("analyzeResult") or {}
		tables = analyze_result.get("tables") or []
		if not tables:
			return None

		buffer = StringIO()
		writer = csv.writer(buffer)
		writer.writerow(
			[
				"tableIndex",
				"rowIndex",
				"columnIndex",
				"rowSpan",
				"columnSpan",
				"kind",
				"content",
				"confidence",
			]
		)
		for table_index, table in enumerate(tables):
			for cell in table.get("cells") or []:
				writer.writerow(
					[
						table_index,
						cell.get("rowIndex"),
						cell.get("columnIndex"),
						cell.get("rowSpan", 1),
						cell.get("columnSpan", 1),
						cell.get("kind"),
						(cell.get("content") or "").replace("\n", " ").strip(),
						cell.get("confidence"),
					]
				)

		return buffer.getvalue().encode("utf-8")


def _safe_json(resp: requests.Response) -> dict:
	try:
		return resp.json()
	except Exception:
		return {"text": (resp.text or "")[:2000]}

