from __future__ import annotations
import csv
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union
import argparse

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
    pages_data = _load_json_pages(pages)
    output_path = Path(output_csv_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    all_classified: List[ClassifiedBlock] = []

    # Estimate a sane "text grid" from the input coordinates. Using span offsets
    # (document text indices) for columns tends to explode widths and misalign rows.
    char_width_samples: List[float] = []

    for page in pages_data:
        angle_deg = _get_page_angle_degrees(page)
        angle_rad = math.radians(-angle_deg)  # rotate back to 0 degrees

        size = _get_page_size(page)
        if size:
            w, h = size
            center = (w / 2.0, h / 2.0)
        else:
            center = (0.0, 0.0)

        blocks = _extract_blocks_from_page(page)
        for b in blocks:
            rotated = _rotate_polygon(b.polygon, angle_rad, center)
            x0, y0, x1, y1 = _bbox(rotated)
            orientation = _classify_orientation(rotated, deg_tol=deg_tol)
            col_offset = b.spans[0].offset if b.spans else 0

            text_len = len(b.content.strip())
            bw = max(0.0, x1 - x0)
            if text_len >= 5 and bw > 0:
                # Keep in a reasonable range; helps avoid outliers.
                cw = bw / float(text_len)
                if 0 < cw < 2:
                    char_width_samples.append(cw)

            all_classified.append(
                ClassifiedBlock(
                    block=b,
                    orientation=orientation,
                    x_left=x0,
                    y_top=y0,
                    x_mid=(x0 + x1) / 2.0,
                    y_mid=(y0 + y1) / 2.0,
                    bbox_w=max(0.0, x1 - x0),
                    bbox_h=max(0.0, y1 - y0),
                    col_offset=col_offset,
                )
            )

    # Column step: ~4 characters wide tends to give stable, not-too-wide CSVs.
    median_char_w = _median_positive(char_width_samples)
    if median_char_w is None:
        median_char_w = 0.05
    col_step = max(median_char_w * 4.0, 1e-6)

    # Global base column so "normalize_offsets" keeps alignment across all rows
    # while trimming consistent left margin.
    global_min_col = 0
    if normalize_offsets and all_classified:
        global_min_col = min(int(max(0.0, c.x_left) / col_step) for c in all_classified)

    # Group into visual rows primarily by y, keeping vertical blocks separate.
    non_vertical = [c for c in all_classified if c.orientation != "vertical"]
    vertical = [c for c in all_classified if c.orientation == "vertical"]

    typical_h = _median_positive(c.bbox_h for c in non_vertical)
    tuned_row_tol = max((typical_h or 0.0) * 0.60, 1e-6)
    row_tol = group_bin_px
    if row_tol <= 0 or row_tol > tuned_row_tol * 10:
        row_tol = tuned_row_tol

    groups_rows = _group_by_axis_tolerance(non_vertical, axis="y", tol=row_tol)
    groups_v = _group_blocks(vertical, "vertical", bin_size=group_bin_px)

    rows: List[List[str]] = []

    prev_row_y: Optional[float] = None
    section_gap = max((typical_h or 0.0) * 3.0, row_tol * 3.0)

    for g in groups_rows:
        # If there's a large vertical gap, insert a blank row to separate sections
        # (e.g., header vs table vs footer).
        if separate_sections and prev_row_y is not None and g:
            y = float(g[0].y_mid)
            if abs(y - prev_row_y) > section_gap and rows:
                rows.append([])
            prev_row_y = y
        elif g:
            prev_row_y = float(g[0].y_mid)

        r = _row_from_group(g, col_step, col_base=global_min_col)
        if r:
            rows.append(r)

    if separate_sections and rows and groups_v:
        rows.append([])

    for g in groups_v:
        r = _row_from_group(g, col_step, col_base=global_min_col)
        if r:
            rows.append(r)

    with open(output_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, delimiter=",", quoting=csv.QUOTE_MINIMAL)
        for r in rows:
            writer.writerow(r)

    return output_path


__all__ = ["export_invoice_pages_to_csv"]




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