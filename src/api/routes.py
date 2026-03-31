from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, File, Form, Query, UploadFile
from fastapi.responses import RedirectResponse, Response

from api.deps import BearerAuthDep, TenantIdDep
from core.exceptions import NotFoundError, ValidationError
from services.document_srv import DocumentService
from services.export_srv import ExportService
from services.ingestion_srv import IngestionService
from services.summary_srv import SummaryService


router = APIRouter()

_ALLOWED_ARTIFACTS = {"invoice.json", "tables.csv", "summary.json", "page_text.zip"}


documents = DocumentService()
ingestion = IngestionService()
exports = ExportService()
summaries = SummaryService()


@router.get("/health", tags=["Health"])
def health() -> dict:
    return {"status": "ok"}


@router.post("/documents", tags=["Ingestion"], status_code=201, dependencies=[BearerAuthDep])
async def upload_document(
    file: UploadFile = File(...),
    tenantId: str = TenantIdDep #| None = Form(None),
) -> dict:
    tenant_id = tenantId or "default"

    filename = file.filename or "document.pdf"
    content = await file.read()

    return documents.upload_document(tenant_id=tenant_id, filename=filename, pdf_bytes=content)


@router.get("/documents/{documentId}", tags=["Documents"], dependencies=[BearerAuthDep])
def get_document(
    documentId: str,
    tenant_id: str = TenantIdDep,
) -> dict:
    return documents.get_document(tenant_id=tenant_id, document_id=documentId)


@router.post(
    "/documents/{documentId}/process",
    tags=["Ingestion"],
    status_code=202,
    dependencies=[BearerAuthDep],
)
def process_document(
    documentId: str,
    tenant_id: str = TenantIdDep,
    body: dict[str, Any] | None = Body(default=None),
) -> dict:
    body = body or {}
    return ingestion.process_document(
        tenant_id=tenant_id,
        document_id=documentId,
        force_reprocess=bool(body.get("forceReprocess", False)),
        pipeline_version=body.get("pipelineVersion"),
        options=body.get("options"),
    )


@router.get("/process/{processJobId}", tags=["Ingestion"], dependencies=[BearerAuthDep])
def get_process_job(processJobId: str) -> dict:
    return ingestion.get_process_job(process_job_id=processJobId)


@router.get(
    "/documents/{documentId}/artifacts",
    tags=["Documents"],
    dependencies=[BearerAuthDep],
)
def list_artifacts(documentId: str, tenant_id: str = TenantIdDep) -> dict:
    return documents.list_artifacts(tenant_id=tenant_id, document_id=documentId)


@router.get(
    "/documents/{documentId}/artifacts/{artifactName}",
    tags=["Documents"],
    dependencies=[BearerAuthDep],
)
def download_artifact(
    documentId: str,
    artifactName: str,
    tenant_id: str = TenantIdDep,
) -> Response:
    if artifactName not in _ALLOWED_ARTIFACTS:
        raise NotFoundError("Artifact not found")

    result = documents.download_artifact(
        tenant_id=tenant_id,
        document_id=documentId,
        artifact_name=artifactName,
        prefer_signed_url=True,
    )

    if result["downloadType"] == "url":
        # Spec allows redirect to signed URL.
        return RedirectResponse(url=result["url"], status_code=302)

    content: bytes = result["content"]
    return Response(content=content, media_type=result["contentType"])


@router.post("/exports", tags=["Exports"], status_code=202, dependencies=[BearerAuthDep])
def create_export_job(
    body: dict[str, Any] = Body(...),
    tenant_id: str = TenantIdDep,
) -> dict:
    fmt = body.get("format")
    document_ids = body.get("documentIds")
    if not isinstance(document_ids, list):
        # Prevent treating a string as an iterable of characters.
        raise ValidationError("documentIds must be an array")
    pages = body.get("pages")
    mapping_profile_id = body.get("mappingProfileId")
    options = body.get("options")

    return exports.create_export_job(
        tenant_id=tenant_id,
        format=str(fmt) if fmt is not None else "",
        document_ids=[str(d) for d in document_ids],
        pages=pages if isinstance(pages, list) else None,
        mapping_profile_id=mapping_profile_id,
        options=options if isinstance(options, dict) else None,
    )


@router.get("/exports/{exportJobId}", tags=["Exports"], dependencies=[BearerAuthDep])
def get_export_job(exportJobId: str) -> dict:
    return exports.get_export_job(export_job_id=exportJobId)


@router.get("/exports/{exportJobId}/download", tags=["Exports"], dependencies=[BearerAuthDep])
def download_export(
    exportJobId: str,
    downloadType: str = Query("BUNDLE"),
    documentId: str | None = Query(default=None),
    pageNumber: int | None = Query(default=None),
) -> Response:
    result = exports.download_export(
        export_job_id=exportJobId,
        download_type=downloadType,
        document_id=documentId,
        page_number=pageNumber,
        prefer_signed_url=True,
    )

    if result["downloadType"] == "url":
        return RedirectResponse(url=result["url"], status_code=302)

    content: bytes = result["content"]
    return Response(content=content, media_type=result["contentType"])


@router.post("/exports/summary", tags=["Summaries"], status_code=202, dependencies=[BearerAuthDep])
def create_summary_job(
    body: dict[str, Any] = Body(...),
    tenant_id: str = TenantIdDep,
) -> dict:
    document_ids = body.get("documentIds")
    if not isinstance(document_ids, list):
        raise ValidationError("documentIds must be an array")

    style = body.get("style")
    destination = body.get("destination")

    return summaries.create_summary_job(
        tenant_id=tenant_id,
        document_ids=[str(d) for d in document_ids],
        style=str(style) if style is not None else None,
        destination=destination if isinstance(destination, dict) else None,
    )


@router.get("/exports/summary/{summaryJobId}", tags=["Summaries"], dependencies=[BearerAuthDep])
def get_summary_job(summaryJobId: str) -> dict:
    return summaries.get_summary_job(summary_job_id=summaryJobId)


@router.get(
    "/exports/summary/{summaryJobId}/download",
    tags=["Summaries"],
    dependencies=[BearerAuthDep],
)
def download_summary(summaryJobId: str) -> Response:
    result = summaries.download_summary(summary_job_id=summaryJobId, prefer_signed_url=True)

    if result["downloadType"] == "url":
        return RedirectResponse(url=result["url"], status_code=302)

    content: bytes = result["content"]
    return Response(content=content, media_type=result["contentType"])
