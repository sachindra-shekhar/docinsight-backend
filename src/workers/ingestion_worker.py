import argparse
import base64
import json
import logging
import os
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse
from urllib.request import Request, urlopen
import importlib

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class IngestionJob:
    job_id: str
    invoice_source: str  # local path, http(s) url, or "b64:<...>"
    artifacts_dir: Path


class JobFormatError(ValueError):
    pass


def _read_bytes_from_source(source: str) -> bytes:
    if not source:
        raise JobFormatError("invoice_source is empty")

    if source.startswith("b64:"):
        try:
            return base64.b64decode(source[4:], validate=True)
        except Exception as e:
            raise JobFormatError("invalid base64 invoice_source") from e

    parsed = urlparse(source)
    if parsed.scheme in ("http", "https"):
        req = Request(source, headers={"User-Agent": "docinsights-ingestion-worker/1.0"})
        with urlopen(req, timeout=60) as resp:
            return resp.read()

    p = Path(source).expanduser()
    if not p.exists() or not p.is_file():
        raise JobFormatError(f"invoice file not found: {p}")
    return p.read_bytes()


def _safe_json_dump(obj: Any) -> str:
    def _default(o: Any) -> Any:
        # best-effort serialization
        if hasattr(o, "to_dict") and callable(getattr(o, "to_dict")):
            return o.to_dict()
        if hasattr(o, "__dict__"):
            return dict(o.__dict__)
        return str(o)

    return json.dumps(obj, ensure_ascii=False, indent=2, default=_default)


def _import_azure_doc_insight_srv():
    # Try a few common import paths; keep it flexible.

    candidates = [
        "azure_doc_insight_srv",
        "src.azure_doc_insight_srv",
        "services.azure_doc_insight_srv",
        "docinsights_backend.services.azure_doc_insight_srv",
        "docinsights_backend.src.services.azure_doc_insight_srv",
    ]
    last_exc: Optional[Exception] = None
    for mod in candidates:
        try:
            return importlib.import_module(mod)
        except Exception as e:
            last_exc = e
    raise ImportError(
        "Unable to import azure_doc_insight_srv.py from known paths. "
        "Ensure it is on PYTHONPATH."
    ) from last_exc


class AzureDocInsightAdapter:
    """
    Adapter to call azure_doc_insight_srv regardless of whether it exposes
    a class-based or function-based API.
    """

    def __init__(self) -> None:
        self.mod = _import_azure_doc_insight_srv()
        self.client = None

        # Prefer class-based service if present.
        for cls_name in ("AzureDocInsightService", "AzureDocInsightSrv", "AzureDocInsightClient"):
            cls = getattr(self.mod, cls_name, None)
            if cls is not None:
                try:
                    self.client = cls()  # type: ignore[call-arg]
                except TypeError:
                    # might require config; fall back to module-level functions
                    self.client = None
                break

    def process_invoice(self, invoice_bytes: bytes, filename: str = "invoice") -> Any:
        # 1) If instantiated client has a suitable method, use it.
        if self.client is not None:
            for meth in ("process_invoice", "analyze_invoice", "process", "analyze"):
                fn = getattr(self.client, meth, None)
                if callable(fn):
                    try:
                        return fn(invoice_bytes=invoice_bytes, filename=filename)
                    except TypeError:
                        # Try positional
                        return fn(invoice_bytes)

        # 2) Try module-level functions.
        for fn_name in ("process_invoice", "analyze_invoice", "process", "analyze"):
            fn = getattr(self.mod, fn_name, None)
            if callable(fn):
                try:
                    return fn(invoice_bytes=invoice_bytes, filename=filename)
                except TypeError:
                    return fn(invoice_bytes)

        raise AttributeError(
            "azure_doc_insight_srv does not expose a supported API. "
            "Expected a class (AzureDocInsightService/...) or a function "
            "(process_invoice/analyze_invoice/...)."
        )


def _derive_artifacts(result: Any) -> Dict[str, bytes]:
    """
    Produce a set of artifacts to persist.
    Always includes analysis.json. Adds optional text/fields artifacts if found.
    """
    artifacts: Dict[str, bytes] = {}
    artifacts["analysis.json"] = (_safe_json_dump(result) + "\n").encode("utf-8")

    # Best-effort extraction of common fields
    text = None
    fields = None

    # dict-like
    if isinstance(result, dict):
        text = result.get("content") or result.get("text") or result.get("raw_text")
        fields = result.get("fields") or result.get("invoice_fields") or result.get("extracted_fields")

    # object-like
    if text is None:
        for attr in ("content", "text", "raw_text"):
            if hasattr(result, attr):
                text = getattr(result, attr)
                break

    if fields is None:
        for attr in ("fields", "invoice_fields", "extracted_fields"):
            if hasattr(result, attr):
                fields = getattr(result, attr)
                break

    if isinstance(text, str) and text.strip():
        artifacts["invoice_text.txt"] = (text.rstrip() + "\n").encode("utf-8")

    if fields is not None:
        artifacts["invoice_fields.json"] = (_safe_json_dump(fields) + "\n").encode("utf-8")

    return artifacts


def _save_artifacts(artifacts_dir: Path, artifacts: Dict[str, bytes]) -> None:
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    for name, payload in artifacts.items():
        out = artifacts_dir / name
        out.write_bytes(payload)


def _load_job_from_json(job_json: Dict[str, Any]) -> IngestionJob:
    job_id = str(job_json.get("job_id") or job_json.get("id") or uuid.uuid4())
    invoice_source = (
        job_json.get("invoice_source")
        or job_json.get("invoice_path")
        or job_json.get("document_path")
        or job_json.get("document_url")
        or job_json.get("source")
    )
    if not invoice_source or not isinstance(invoice_source, str):
        raise JobFormatError(
            "job JSON must include one of: invoice_source, invoice_path, document_path, document_url, source"
        )

    artifacts_dir_raw = job_json.get("artifacts_dir") or job_json.get("output_dir") or job_json.get("artifactsPath")
    if artifacts_dir_raw:
        artifacts_dir = Path(str(artifacts_dir_raw)).expanduser()
    else:
        artifacts_dir = Path.cwd() / "artifacts" / job_id

    return IngestionJob(job_id=job_id, invoice_source=invoice_source, artifacts_dir=artifacts_dir)


def read_job(job_path: Optional[str]) -> IngestionJob:
    """
    Reads a job definition from:
      - a JSON file path (if provided)
      - env var JOB_JSON (if set)
      - stdin (fallback)
    """
    if job_path:
        p = Path(job_path).expanduser()
        if not p.exists():
            raise FileNotFoundError(f"job file not found: {p}")
        job_json = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(job_json, dict):
            raise JobFormatError("job file must contain a JSON object")
        return _load_job_from_json(job_json)

    env = os.getenv("JOB_JSON")
    if env:
        job_json = json.loads(env)
        if not isinstance(job_json, dict):
            raise JobFormatError("JOB_JSON must be a JSON object")
        return _load_job_from_json(job_json)

    # stdin
    raw = sys.stdin.read().strip()
    if not raw:
        raise JobFormatError("no job provided (pass --job, set JOB_JSON, or pipe JSON to stdin)")
    job_json = json.loads(raw)
    if not isinstance(job_json, dict):
        raise JobFormatError("stdin job must be a JSON object")
    return _load_job_from_json(job_json)


def process_job(job: IngestionJob) -> Path:
    logger.info("Processing job_id=%s source=%s", job.job_id, job.invoice_source)

    invoice_bytes = _read_bytes_from_source(job.invoice_source)
    adapter = AzureDocInsightAdapter()
    result = adapter.process_invoice(invoice_bytes, filename=f"{job.job_id}.pdf")

    artifacts = _derive_artifacts(result)
    _save_artifacts(job.artifacts_dir, artifacts)

    logger.info("Saved %d artifacts to %s", len(artifacts), job.artifacts_dir)
    return job.artifacts_dir


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s - %(message)s",
    )


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Ingestion worker: process invoice and save artifacts.")
    parser.add_argument(
        "--job",
        dest="job_path",
        default=None,
        help="Path to a job JSON file. If omitted, uses JOB_JSON or stdin.",
    )
    parser.add_argument(
        "--log-level",
        default=os.getenv("LOG_LEVEL", "INFO"),
        help="Logging level (DEBUG, INFO, WARNING, ERROR). Default: INFO",
    )
    args = parser.parse_args(argv)

    _configure_logging(args.log_level)

    try:
        job = read_job(args.job_path)
        out_dir = process_job(job)
        # Print output directory so orchestrators can capture it.
        print(str(out_dir))
        return 0
    except Exception:
        logger.exception("Job failed")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())