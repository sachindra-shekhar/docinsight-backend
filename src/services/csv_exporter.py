from __future__ import annotations

import csv
import io
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

Point = Tuple[float, float]


@dataclass(frozen=True)
class CsvExportOptions:
    deg_tol: float = 10.0
    group_bin: float = 6.0
    normalize_offsets: bool = True
    separate_sections: bool = True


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
            center = center + (v - center) / float(len(current))
        else:
            groups.append(sorted(current, key=row_sort))
            current = [it]
            center = v

    if current:
        groups.append(sorted(current, key=row_sort))

    return groups


def _get_page_angle_degrees(page: Mapping[str, Any]) -> float:
    for k in ("angle", "pageAngle", "page_angle", "pageRotation", "rotation"):
        v = page.get(k)
        if isinstance(v, (int, float)):
            return float(v)
    return 0.0


def _get_page_size(page: Mapping[str, Any]) -> Optional[Tuple[float, float]]:
    for keys in (("width", "height"), ("pageWidth", "pageHeight")):
        w, h = page.get(keys[0]), page.get(keys[1])
        if isinstance(w, (int, float)) and isinstance(h, (int, float)):
            return float(w), float(h)

    dims = page.get("dimensions")
    if isinstance(dims, Mapping):
        w, h = dims.get("width"), dims.get("height")
        if isinstance(w, (int, float)) and isinstance(h, (int, float)):
            return float(w), float(h)

    return None


def _to_points(poly: Any) -> List[Point]:
    if isinstance(poly, Mapping):
        poly = poly.get("points")

    if not isinstance(poly, Sequence) or isinstance(poly, (str, bytes)):
        raise ValueError("Expected polygon sequence")

    if len(poly) == 8 and all(isinstance(v, (int, float)) for v in poly):
        return [(float(poly[i]), float(poly[i + 1])) for i in range(0, 8, 2)]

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
    pts = sorted(points, key=lambda t: (t[1], t[0]))
    p1, p2 = pts[0], pts[1]
    if p2[0] < p1[0]:
        p1, p2 = p2, p1
    dx = p2[0] - p1[0]
    dy = p2[1] - p1[1]
    return math.atan2(dy, dx)


def _classify_orientation(points: List[Point], deg_tol: float) -> str:
    a = _top_edge_angle(points)
    while a <= -math.pi:
        a += 2 * math.pi
    while a > math.pi:
        a -= 2 * math.pi

    tol = math.radians(deg_tol)

    if abs(a) <= tol or abs(abs(a) - math.pi) <= tol:
        return "horizontal"
    if abs(abs(a) - (math.pi / 2)) <= tol:
        return "vertical"
    return "skew"


def _bbox(points: List[Point]) -> Tuple[float, float, float, float]:
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def _extract_blocks_from_page(page: Mapping[str, Any]) -> List[TextBlock]:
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
    items = [c for c in classified if c.orientation == orientation]
    if not items:
        return []

    if orientation == "vertical":
        typical = _median_positive(c.bbox_w for c in items)
    else:
        typical = _median_positive(c.bbox_h for c in items)

    tuned_tol: Optional[float] = None
    if typical is not None:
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


def pages_from_source_json(source: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """Extract per-page dicts from common Doc Intelligence wrapper shapes."""

    data: Any = source

    if isinstance(data, Mapping):
        pages = data.get("pages")
        if isinstance(pages, list):
            return [p for p in pages if isinstance(p, Mapping)]

        analyze_result = data.get("analyzeResult")
        if isinstance(analyze_result, Mapping):
            pages = analyze_result.get("pages")
            if isinstance(pages, list):
                return [p for p in pages if isinstance(p, Mapping)]

            read_results = analyze_result.get("readResults")
            if isinstance(read_results, list):
                return [p for p in read_results if isinstance(p, Mapping)]

        read_results = data.get("readResults")
        if isinstance(read_results, list):
            return [p for p in read_results if isinstance(p, Mapping)]

        return [data]

    if isinstance(data, list):
        return [p for p in data if isinstance(p, Mapping)]

    raise ValueError("Unsupported JSON format; expected an object or an array.")


class CsvExporter:
    """Exports Doc Intelligence-like JSON page(s) to layout-ish CSV."""

    def export(self, pages: Iterable[Mapping[str, Any]], *, options: CsvExportOptions | None = None) -> bytes:
        options = options or CsvExportOptions()
        pages_data = [dict(p) for p in pages]

        all_classified: List[ClassifiedBlock] = []
        char_width_samples: List[float] = []

        for page in pages_data:
            angle_deg = _get_page_angle_degrees(page)
            angle_rad = math.radians(-angle_deg)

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
                orientation = _classify_orientation(rotated, deg_tol=options.deg_tol)
                col_offset = b.spans[0].offset if b.spans else 0

                text_len = len(b.content.strip())
                bw = max(0.0, x1 - x0)
                if text_len >= 5 and bw > 0:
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

        median_char_w = _median_positive(char_width_samples)
        if median_char_w is None:
            median_char_w = 0.05
        col_step = max(median_char_w * 4.0, 1e-6)

        global_min_col = 0
        if options.normalize_offsets and all_classified:
            global_min_col = min(int(max(0.0, c.x_left) / col_step) for c in all_classified)

        non_vertical = [c for c in all_classified if c.orientation != "vertical"]
        vertical = [c for c in all_classified if c.orientation == "vertical"]

        typical_h = _median_positive(c.bbox_h for c in non_vertical)
        tuned_row_tol = max((typical_h or 0.0) * 0.60, 1e-6)
        row_tol = options.group_bin
        if row_tol <= 0 or row_tol > tuned_row_tol * 10:
            row_tol = tuned_row_tol

        groups_rows = _group_by_axis_tolerance(non_vertical, axis="y", tol=row_tol)
        groups_v = _group_blocks(vertical, "vertical", bin_size=options.group_bin)

        rows: List[List[str]] = []

        prev_row_y: Optional[float] = None
        section_gap = max((typical_h or 0.0) * 3.0, row_tol * 3.0)

        for g in groups_rows:
            if options.separate_sections and prev_row_y is not None and g:
                y = float(g[0].y_mid)
                if abs(y - prev_row_y) > section_gap and rows:
                    rows.append([])
                prev_row_y = y
            elif g:
                prev_row_y = float(g[0].y_mid)

            r = _row_from_group(g, col_step, col_base=global_min_col)
            if r:
                rows.append(r)

        if options.separate_sections and rows and groups_v:
            rows.append([])

        for g in groups_v:
            r = _row_from_group(g, col_step, col_base=global_min_col)
            if r:
                rows.append(r)

        buf = io.StringIO(newline="")
        writer = csv.writer(buf, delimiter=",", quoting=csv.QUOTE_MINIMAL)
        for r in rows:
            writer.writerow(r)
        return buf.getvalue().encode("utf-8")

    def export_to_path(
        self,
        pages: Iterable[Union[str, Path, Mapping[str, Any]]],
        output_csv_path: Union[str, Path],
        *,
        options: CsvExportOptions | None = None,
    ) -> Path:
        # convenience wrapper for scripts
        loaded: List[Mapping[str, Any]] = []
        for p in pages:
            if isinstance(p, (str, Path)):
                with open(p, "r", encoding="utf-8") as f:
                    loaded.append(json.load(f))
            else:
                loaded.append(dict(p))

        out = Path(output_csv_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(self.export(loaded, options=options))
        return out


__all__ = ["CsvExporter", "CsvExportOptions", "pages_from_source_json"]
