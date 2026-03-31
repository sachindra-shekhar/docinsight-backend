from __future__ import annotations
import csv
import io
import json
import math
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union
import argparse

from core.config import Settings, get_settings
from core.exceptions import ConflictError, NotFoundError, ServiceError, UnprocessableError, ValidationError
from services.csv_exporter import CsvExporter, CsvExportOptions, pages_from_source_json
from services.document_srv import DocumentService
from services.xlsx_exporter import XlsxExporter
from utils.id_generator import new_export_job_id
from utils.storage import AzureBlobStorage, LocalFileStorage, Storage, utc_now_iso

Point = Tuple[float, float]


@dataclass(frozen=True)
class Span:
    offset: int
    length: int


@dataclass(frozen=True)
class TextBlock:
    content: str
    spans: List[Span]
    polygon: List[Point]  # 4 points


@dataclass(frozen=True)
class ClassifiedBlock:
    block: TextBlock
    orientation: str  # "horizontal" | "vertical" | "skew"
    x_left: float
    y_top: float
    x_mid: float
    y_mid: float
    bbox_w: float
    bbox_h: float
    col_offset: int


def _median_positive(values: Iterable[float]) -> Optional[float]:
    vals = [v for v in values if isinstance(v, (int, float)) and v > 0]
    if not vals:
        return None
    vals.sort()
    return float(vals[len(vals) // 2])


def _group_by_axis_tolerance(
    items: List[ClassifiedBlock],
    *,
    axis: str,
    tol: float,
) -> List[List[ClassifiedBlock]]:
    if not items:
        return []

    if tol <= 0:
        tol = 1e-6

    if axis == "y":
        sort_key = lambda c: (c.y_mid, c.x_mid)
        axis_val = lambda c: c.y_mid
        row_sort = lambda c: (c.x_mid, c.y_mid)
    elif axis == "x":
        sort_key = lambda c: (c.x_mid, c.y_mid)
        axis_val = lambda c: c.x_mid
        row_sort = lambda c: (c.y_mid, c.x_mid)
    else:
        raise ValueError("axis must be 'x' or 'y'")

    items_sorted = sorted(items, key=sort_key)
    groups: List[List[ClassifiedBlock]] = []

    current: List[ClassifiedBlock] = []
    center: Optional[float] = None

    for it in items_sorted:
        v = float(axis_val(it))
        if center is None:
            current = [it]
            center = v
            continue

        if abs(v - center) <= tol:
            current.append(it)
            # Update center as running mean for stability.
            center = center + (v - center) / float(len(current))
        else:
            groups.append(sorted(current, key=row_sort))
            current = [it]
            center = v

    if current:
        groups.append(sorted(current, key=row_sort))

    return groups


def _load_json_pages(
    pages: Iterable[Union[str, Path, Mapping[str, Any]]],
) -> List[Dict[str, Any]]:
    loaded: List[Dict[str, Any]] = []
    for p in pages:
        if isinstance(p, (str, Path)):
            with open(p, "r", encoding="utf-8") as f:
                loaded.append(json.load(f))
        else:
            loaded.append(dict(p))
    return loaded


def _get_page_angle_degrees(page: Mapping[str, Any]) -> float:
    # Common keys seen in OCR/Doc Intelligence-like JSON.
    for k in ("angle", "pageAngle", "page_angle", "pageRotation", "rotation"):
        v = page.get(k)
        if isinstance(v, (int, float)):
            return float(v)
    return 0.0


def _get_page_size(page: Mapping[str, Any]) -> Optional[Tuple[float, float]]:
    # Try common layouts. If unknown, rotation will be around (0,0).
    for keys in (("width", "height"), ("pageWidth", "pageHeight")):
        w, h = page.get(keys[0]), page.get(keys[1])
        if isinstance(w, (int, float)) and isinstance(h, (int, float)):
            return float(w), float(h)

    # Sometimes nested like {"dimensions":{"width":...,"height":...}}
    dims = page.get("dimensions")
    if isinstance(dims, Mapping):
        w, h = dims.get("width"), dims.get("height")
        if isinstance(w, (int, float)) and isinstance(h, (int, float)):
            return float(w), float(h)

    return None


def _to_points(poly: Any) -> List[Point]:
    # Common shapes:
    #  - [x1,y1,x2,y2,x3,y3,x4,y4]
    #  - [{"x":..,"y":..}, ...] (4 points)
    #  - [[x,y], ...] (4 points)
    #  - {"points":[...]} (either of the above)
    if isinstance(poly, Mapping):
        poly = poly.get("points")

    if not isinstance(poly, Sequence) or isinstance(poly, (str, bytes)):
        raise ValueError("Expected polygon sequence")

    # 8-number flat list
    if len(poly) == 8 and all(isinstance(v, (int, float)) for v in poly):
        return [(float(poly[i]), float(poly[i + 1])) for i in range(0, 8, 2)]

    # 4 points as dicts or pairs
    if len(poly) == 4:
        pts: List[Point] = []
        for p in poly:
            if isinstance(p, Mapping):
                x, y = p.get("x"), p.get("y")
                if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
                    raise ValueError("Invalid point mapping in polygon")
                pts.append((float(x), float(y)))
            elif isinstance(p, Sequence) and not isinstance(p, (str, bytes)) and len(p) == 2:
                x, y = p[0], p[1]
                if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
                    raise ValueError("Invalid point pair in polygon")
                pts.append((float(x), float(y)))
            else:
                raise ValueError("Invalid point in polygon")
        return pts

    raise ValueError(f"Unsupported polygon format; got length {len(poly)}")


def _rotate_point(p: Point, radians: float, center: Point) -> Point:
    x, y = p
    cx, cy = center
    x -= cx
    y -= cy
    cos_r = math.cos(radians)
    sin_r = math.sin(radians)
    xr = x * cos_r - y * sin_r
    yr = x * sin_r + y * cos_r
    return xr + cx, yr + cy


def _rotate_polygon(points: List[Point], radians: float, center: Point) -> List[Point]:
    return [_rotate_point(p, radians, center) for p in points]


def _top_edge_angle(points: List[Point]) -> float:
    """
    Estimate the top edge direction angle (radians) using the two top-most points
    (smallest y), ordered left->right.
    """
    pts = sorted(points, key=lambda t: (t[1], t[0]))
    p1, p2 = pts[0], pts[1]
    # Ensure left->right
    if p2[0] < p1[0]:
        p1, p2 = p2, p1
    dx = p2[0] - p1[0]
    dy = p2[1] - p1[1]
    return math.atan2(dy, dx)


def _classify_orientation(points: List[Point], deg_tol: float = 10.0) -> str:
    """
    Classify block orientation based on top-edge angle after page rotation correction.
    """
    a = _top_edge_angle(points)
    # Normalize to [-pi, pi]
    while a <= -math.pi:
        a += 2 * math.pi
    while a > math.pi:
        a -= 2 * math.pi

    tol = math.radians(deg_tol)

    # Horizontal near 0 or pi
    if abs(a) <= tol or abs(abs(a) - math.pi) <= tol:
        return "horizontal"

    # Vertical near +/- pi/2
    if abs(abs(a) - (math.pi / 2)) <= tol:
        return "vertical"

    return "skew"


def _bbox(points: List[Point]) -> Tuple[float, float, float, float]:
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def _extract_blocks_from_page(page: Mapping[str, Any]) -> List[TextBlock]:
    # Try common locations for "lines" depending on JSON schema.
    lines = page.get("lines")
    if not isinstance(lines, list):
        for alt in ("textLines", "text_lines"):
            lines = page.get(alt)
            if isinstance(lines, list):
                break

    if not isinstance(lines, list):
        return []

    blocks: List[TextBlock] = []
    for ln in lines:
        if not isinstance(ln, Mapping):
            continue

        content = ln.get("content")
        if not isinstance(content, str):
            content = ln.get("text")
        if not isinstance(content, str):
            continue

        poly = ln.get("polygon")
        if poly is None:
            poly = ln.get("boundingPolygon")
        if poly is None:
            poly = ln.get("boundingBox")
        if poly is None:
            poly = ln.get("bounding_box")

        spans_raw = ln.get("spans")
        if spans_raw is None:
            spans_raw = ln.get("span")

        if isinstance(spans_raw, Mapping):
            spans_raw = [spans_raw]
        if not isinstance(spans_raw, list):
            spans_raw = []

        spans: List[Span] = []
        for s in spans_raw:
            if not isinstance(s, Mapping):
                continue
            off = s.get("offset")
            length = s.get("length")
            if isinstance(off, int) and isinstance(length, int):
                spans.append(Span(offset=off, length=length))

        try:
            pts = _to_points(poly)
        except ValueError:
            continue

        blocks.append(TextBlock(content=content, spans=spans, polygon=pts))
    return blocks


def _group_blocks(
    classified: List[ClassifiedBlock],
    orientation: str,
    bin_size: float,
) -> List[List[ClassifiedBlock]]:
    """
    Group by y_top for horizontal/skew, by x_left for vertical using binning.
    """
    items = [c for c in classified if c.orientation == orientation]
    if not items:
        return []

    # Auto-tune bin size when source coordinates are not pixels (e.g., PDFs often
    # use inches). A too-large bin size collapses everything into a single row.
    if orientation == "vertical":
        typical = _median_positive(c.bbox_w for c in items)
    else:
        typical = _median_positive(c.bbox_h for c in items)

    tuned_tol: Optional[float] = None
    if typical is not None:
        # Use a fraction of the typical block size as a grouping tolerance.
        tuned_tol = max(typical * 0.60, 1e-6)

    effective_tol = bin_size
    if tuned_tol is not None:
        if effective_tol <= 0:
            effective_tol = tuned_tol
        elif effective_tol > tuned_tol * 10:
            effective_tol = tuned_tol

    if orientation == "vertical":
        return _group_by_axis_tolerance(items, axis="x", tol=effective_tol)
    return _group_by_axis_tolerance(items, axis="y", tol=effective_tol)


def _row_from_group(
    group: List[ClassifiedBlock],
    col_step: float,
    *,
    col_base: int = 0,
) -> List[str]:
    """
    Create a CSV row approximating visual columns using x positions.
    """
    if col_step <= 0:
        col_step = 1e-6

    col_to_text: Dict[int, str] = {}
    for c in group:
        col = int(max(0.0, c.x_left) / col_step) - col_base
        if col < 0:
            col = 0
        text = c.block.content.strip()
        if not text:
            continue
        if col in col_to_text:
            # If multiple fragments land on same column, keep both.
            col_to_text[col] = f"{col_to_text[col]} {text}".strip()
        else:
            col_to_text[col] = text

    if not col_to_text:
        return []

    max_col = max(col_to_text.keys())
    row = [""] * (max_col + 1)
    for col, text in col_to_text.items():
        row[col] = text
    return row


def export_invoice_pages_to_csv(
    pages: Iterable[Union[str, Path, Mapping[str, Any]]],
    output_csv_path: Union[str, Path],
    *,
    deg_tol: float = 10.0,
    group_bin_px: float = 6.0,
    normalize_offsets: bool = True,
    separate_sections: bool = True,
) -> Path:
    """
    Create a CSV approximating the visual layout of an invoice by:
      1) rotating each page's polygons by -pageAngle (to align to 0 degrees),
      2) classifying each block as horizontal / vertical / skew,
      3) grouping blocks by common y (horizontal/skew) or x (vertical),
      4) creating a CSV row where span.offset becomes "N empty columns before content".

    Parameters
    ----------
    pages:
        Iterable of JSON file paths OR already-loaded page dicts.
        Each page dict should have:
          - lines: [{content, spans:[{offset,length}], polygon:[8 numbers]}]
          - angle/pageAngle: page rotation in degrees (optional)
          - width/height (optional; used to rotate around page center)
    output_csv_path:
        Destination CSV file path.
    deg_tol:
        Orientation tolerance (degrees) used for classifying horizontal/vertical.
    group_bin_px:
        Grouping bin size for y/x alignment after rotation correction.
        Note: input coordinates can be in non-pixel units (e.g., inches for PDFs).
        If the provided value is far too large for the detected coordinate scale,
        an automatic smaller bin size is used to avoid collapsing many lines into
        a single CSV row.
    normalize_offsets:
        If True, offsets in each produced row are normalized to start at 0
        (prevents extremely wide CSV due to global document offsets).
        If False, uses raw offsets literally.
    separate_sections:
        If True, outputs horizontal rows, then an empty row, then vertical, then an empty
        row, then skew.

    Returns
    -------
    Path to the written CSV.
    """
    # Delegates to the reusable exporter implementation.
    exporter = CsvExporter()
    options = CsvExportOptions(
        deg_tol=deg_tol,
        group_bin=group_bin_px,
        normalize_offsets=normalize_offsets,
        separate_sections=separate_sections,
    )
    return exporter.export_to_path(pages, output_csv_path, options=options)


def _get_storage(settings: Settings) -> Storage:
    mode = (settings.storage_mode or "").lower()
    if mode == "local" or not settings.azure_storage_connection_string:
        return LocalFileStorage(settings.local_storage_root)
    return AzureBlobStorage(settings.azure_storage_connection_string, settings.azure_storage_container)


def _doc_meta_blob(tenant_id: str, document_id: str) -> str:
    return f"{tenant_id}/{document_id}/document.json"


def _invoice_artifact_blob(tenant_id: str, document_id: str) -> str:
    return f"{tenant_id}/{document_id}/artifacts/invoice.json"


def _export_job_blob(export_job_id: str) -> str:
    return f"exports/{export_job_id}.json"


def _export_manifest_blob(export_job_id: str) -> str:
    return f"exports/{export_job_id}/manifest.json"


def _export_bundle_blob(export_job_id: str) -> str:
    return f"exports/{export_job_id}/bundle.zip"


def _export_page_blob(export_job_id: str, document_id: str, page_number: int) -> str:
    return f"exports/{export_job_id}/pages/{document_id}/page_{page_number}.csv"


def _download_url(export_job_id: str, *, download_type: str, document_id: str | None = None, page_number: int | None = None) -> str:
    base = f"/exports/{export_job_id}/download?downloadType={download_type}"
    if download_type == "PAGE":
        if not document_id or not page_number:
            return base
        return f"{base}&documentId={document_id}&pageNumber={page_number}"
    return base


class ExportService:
    """Implements export job creation/status/download for multiple formats.

    Currently supports format=CSV.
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

    def create_export_job(
        self,
        *,
        tenant_id: str,
        format: str,
        document_ids: Sequence[str],
        pages: Sequence[Mapping[str, Any]] | None = None,
        mapping_profile_id: str | None = None,
        options: Mapping[str, Any] | None = None,
    ) -> dict:
        if not document_ids:
            raise ValidationError("documentIds must not be empty")

        fmt = (format or "").strip().upper()
        if not fmt:
            raise ValidationError("format is required")
        exporter = self._resolve_exporter(fmt)

        # Validate documents are INGESTED.
        for doc_id in document_ids:
            try:
                meta = self._documents.get_document(tenant_id=tenant_id, document_id=doc_id)
            except NotFoundError as exc:
                raise UnprocessableError(f"Invalid documentId: {doc_id}") from exc
            if meta.get("status") != "INGESTED":
                raise ConflictError(f"Document not ingested: {doc_id}")
            if not self._storage.exists(blob_name=_invoice_artifact_blob(tenant_id, doc_id)):
                raise ConflictError(f"Missing invoice.json artifact for: {doc_id}")

        export_job_id = new_export_job_id()
        job: dict[str, Any] = {
            "exportJobId": export_job_id,
            "status": "RUNNING",
            "createdAt": utc_now_iso(),
            "format": fmt,
            "documentIds": list(document_ids),
        }
        if mapping_profile_id:
            job["mappingProfileId"] = mapping_profile_id

        self._store_job(job)

        try:
            selected_pages = self._normalize_page_selection(pages)
            page_results: list[dict[str, Any]] = []

            for doc_id in document_ids:
                invoice = self._load_invoice_json(tenant_id=tenant_id, document_id=doc_id)
                doc_pages = pages_from_source_json(invoice)

                if selected_pages.get(doc_id):
                    page_numbers = sorted(selected_pages[doc_id])
                else:
                    page_numbers = [int(p.get("pageNumber", i + 1)) for i, p in enumerate(doc_pages)]

                by_number: dict[int, Mapping[str, Any]] = {}
                for i, p in enumerate(doc_pages):
                    n = p.get("pageNumber")
                    if isinstance(n, int) and n > 0:
                        by_number[n] = p
                    else:
                        by_number[i + 1] = p

                for page_number in page_numbers:
                    page = by_number.get(int(page_number))
                    if page is None:
                        raise UnprocessableError(f"Invalid pageNumber {page_number} for document {doc_id}")

                    csv_bytes = exporter.export([page], options=options)
                    self._storage.upload_bytes(
                        blob_name=_export_page_blob(export_job_id, doc_id, int(page_number)),
                        data=csv_bytes,
                        content_type="text/csv",
                        overwrite=True,
                    )

                    page_results.append(
                        {
                            "page": {"documentId": doc_id, "pageNumber": int(page_number)},
                            "status": "COMPLETED",
                            "output": {
                                "fileName": f"{doc_id}_page_{int(page_number)}.csv",
                                "contentType": "text/csv",
                                "url": _download_url(
                                    export_job_id,
                                    download_type="PAGE",
                                    document_id=doc_id,
                                    page_number=int(page_number),
                                ),
                            },
                        }
                    )

            bundle_bytes = self._build_bundle_zip(export_job_id, page_results)
            self._storage.upload_bytes(
                blob_name=_export_bundle_blob(export_job_id),
                data=bundle_bytes,
                content_type="application/zip",
                overwrite=True,
            )

            manifest_payload = {
                "exportJobId": export_job_id,
                "format": fmt,
                "createdAt": job["createdAt"],
                "pageResults": page_results,
                "bundle": {
                    "fileName": f"{export_job_id}.zip",
                    "contentType": "application/zip",
                    "url": _download_url(export_job_id, download_type="BUNDLE"),
                },
            }
            self._storage.upload_bytes(
                blob_name=_export_manifest_blob(export_job_id),
                data=json.dumps(manifest_payload, ensure_ascii=False, indent=2).encode("utf-8"),
                content_type="application/json",
                overwrite=True,
            )

            job["status"] = "COMPLETED"
            job["completedAt"] = utc_now_iso()
            job["pageResults"] = page_results
            job["manifest"] = {
                "contentType": "application/json",
                "url": _download_url(export_job_id, download_type="MANIFEST"),
            }
            job["bundle"] = {
                "fileName": f"{export_job_id}.zip",
                "contentType": "application/zip",
                "url": _download_url(export_job_id, download_type="BUNDLE"),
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
            job["error"] = {"code": "export_failed", "message": str(exc)}
            self._store_job(job)
            raise ServiceError("Export failed", status_code=500, details={"error": str(exc)}) from exc

    def get_export_job(self, *, export_job_id: str) -> dict:
        raw = self._storage.download_bytes(blob_name=_export_job_blob(export_job_id))
        return json.loads(raw.decode("utf-8"))

    def download_export(
        self,
        *,
        export_job_id: str,
        download_type: str = "BUNDLE",
        document_id: str | None = None,
        page_number: int | None = None,
        prefer_signed_url: bool = True,
    ) -> dict:
        job = self.get_export_job(export_job_id=export_job_id)
        if job.get("status") != "COMPLETED":
            raise ConflictError("Export not completed")

        dtype = (download_type or "BUNDLE").strip().upper()
        if dtype == "MANIFEST":
            blob_name = _export_manifest_blob(export_job_id)
            file_name = "manifest.json"
            content_type = "application/json"
        elif dtype == "PAGE":
            if not document_id or not page_number:
                raise ValidationError("documentId and pageNumber are required when downloadType=PAGE")
            blob_name = _export_page_blob(export_job_id, document_id, int(page_number))
            file_name = f"{document_id}_page_{int(page_number)}.csv"
            content_type = "text/csv"
        else:
            blob_name = _export_bundle_blob(export_job_id)
            file_name = f"{export_job_id}.zip"
            content_type = "application/zip"

        url = self._storage.get_download_url(blob_name=blob_name) if prefer_signed_url else None
        if url:
            return {
                "downloadType": "url",
                "url": url,
                "contentType": content_type,
                "fileName": file_name,
            }

        content = self._storage.download_bytes(blob_name=blob_name)
        return {
            "downloadType": "bytes",
            "content": content,
            "contentType": content_type,
            "fileName": file_name,
        }

    def _store_job(self, job: Mapping[str, Any]) -> None:
        self._storage.upload_bytes(
            blob_name=_export_job_blob(str(job["exportJobId"])),
            data=json.dumps(dict(job), ensure_ascii=False, indent=2).encode("utf-8"),
            content_type="application/json",
            overwrite=True,
        )

    def _load_invoice_json(self, *, tenant_id: str, document_id: str) -> Mapping[str, Any]:
        raw = self._storage.download_bytes(blob_name=_invoice_artifact_blob(tenant_id, document_id))
        return json.loads(raw.decode("utf-8"))

    def _normalize_page_selection(self, pages: Sequence[Mapping[str, Any]] | None) -> dict[str, set[int]]:
        selected: dict[str, set[int]] = {}
        if not pages:
            return selected

        for p in pages:
            doc_id = p.get("documentId")
            page_number = p.get("pageNumber")
            if not isinstance(doc_id, str) or not doc_id.strip():
                raise ValidationError("pages[].documentId must be a string")
            if not isinstance(page_number, int) or page_number < 1:
                raise ValidationError("pages[].pageNumber must be an integer >= 1")
            selected.setdefault(doc_id, set()).add(int(page_number))

        return selected

    def _resolve_exporter(self, fmt: str):
        if fmt == "CSV":
            csv_exporter = CsvExporter()

            class _CsvAdapter:
                def export(self, pages: Iterable[Mapping[str, Any]], *, options: Mapping[str, Any] | None = None) -> bytes:
                    opts = options or {}
                    csv_opts = CsvExportOptions(
                        deg_tol=float(opts.get("degTol", 10.0)),
                        group_bin=float(opts.get("groupBinPx", 6.0)),
                        normalize_offsets=not bool(opts.get("noNormalizeOffsets", False)),
                        separate_sections=not bool(opts.get("noSeparateSections", False)),
                    )
                    return csv_exporter.export(pages, options=csv_opts)

            return _CsvAdapter()

        if fmt in {"XLSX", "EXCEL", "MS-EXCEL"}:
            return XlsxExporter()

        raise UnprocessableError(f"Unsupported export format: {fmt}")

    def _build_bundle_zip(self, export_job_id: str, page_results: Sequence[Mapping[str, Any]]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for pr in page_results:
                page = pr.get("page") or {}
                doc_id = page.get("documentId")
                page_number = page.get("pageNumber")
                if not isinstance(doc_id, str) or not isinstance(page_number, int):
                    continue
                blob_name = _export_page_blob(export_job_id, doc_id, int(page_number))
                content = self._storage.download_bytes(blob_name=blob_name)
                zf.writestr(f"{doc_id}_page_{int(page_number)}.csv", content)
        return buf.getvalue()


__all__ = ["ExportService", "export_invoice_pages_to_csv"]




def _pages_from_source_json(source_json_path: Union[str, Path]) -> List[Mapping[str, Any]]:
    src = Path(source_json_path)
    with open(src, "r", encoding="utf-8") as f:
        data = json.load(f)

    if isinstance(data, Mapping):
        # Direct doc/page shapes
        pages = data.get("pages")
        if isinstance(pages, list):
            return [p for p in pages if isinstance(p, Mapping)]

        # Azure Doc Intelligence common wrapper: {"analyzeResult": {"pages": [...]}}
        analyze_result = data.get("analyzeResult")
        if isinstance(analyze_result, Mapping):
            pages = analyze_result.get("pages")
            if isinstance(pages, list):
                return [p for p in pages if isinstance(p, Mapping)]

            # Older OCR shape: {"analyzeResult": {"readResults": [...]}}
            read_results = analyze_result.get("readResults")
            if isinstance(read_results, list):
                return [p for p in read_results if isinstance(p, Mapping)]

        # Another common wrapper: {"readResults":[...]}
        read_results = data.get("readResults")
        if isinstance(read_results, list):
            return [p for p in read_results if isinstance(p, Mapping)]

        return [data]

    if isinstance(data, list):
        return [p for p in data if isinstance(p, Mapping)]

    raise ValueError("Unsupported JSON format; expected an object or an array.")


def cli_export_invoice_pages_to_csv(
    source_json_path: Union[str, Path],
    output_dir: Union[str, Path],
    *,
    output_name: Optional[str] = None,
    deg_tol: float = 10.0,
    group_bin_px: float = 6.0,
    normalize_offsets: bool = True,
    separate_sections: bool = True,
) -> Path:
    pages = _pages_from_source_json(source_json_path)

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    src = Path(source_json_path)
    name = output_name or f"{src.stem}.csv"
    out_path = out_dir / name

    return export_invoice_pages_to_csv(
        pages,
        out_path,
        deg_tol=deg_tol,
        group_bin_px=group_bin_px,
        normalize_offsets=normalize_offsets,
        separate_sections=separate_sections,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:

    parser = argparse.ArgumentParser(description="Export invoice JSON pages to CSV.")
    parser.add_argument("source_json", help="Path to a JSON file (doc-level with pages or a single page).")
    parser.add_argument("output_dir", help="Directory to write the CSV into.")
    parser.add_argument("--output-name", default=None, help="CSV filename (default: <source_stem>.csv).")
    parser.add_argument("--deg-tol", type=float, default=10.0, help="Orientation tolerance in degrees.")
    parser.add_argument(
        "--group-bin-px",
        type=float,
        default=6.0,
        help=(
            "Grouping bin size for line/column grouping. "
            "If input coordinates are not pixels (e.g., inches), the value is auto-tuned when too large."
        ),
    )
    parser.add_argument(
        "--no-normalize-offsets",
        action="store_true",
        help="Do not normalize offsets per row (may create very wide CSVs).",
    )
    parser.add_argument(
        "--no-separate-sections",
        action="store_true",
        help="Do not insert empty rows between horizontal/vertical/skew sections.",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)

    out_path = cli_export_invoice_pages_to_csv(
        args.source_json,
        args.output_dir,
        output_name=args.output_name,
        deg_tol=args.deg_tol,
        group_bin_px=args.group_bin_px,
        normalize_offsets=not args.no_normalize_offsets,
        separate_sections=not args.no_separate_sections,
    )
    print(str(out_path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())