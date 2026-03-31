from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from core.exceptions import UnprocessableError


@dataclass(frozen=True)
class XlsxExportOptions:
    pass


class XlsxExporter:
    """Placeholder for future Excel exports."""

    def export(self, pages: Iterable[Mapping[str, Any]], *, options: XlsxExportOptions | None = None) -> bytes:
        raise UnprocessableError("XLSX export is not implemented")


__all__ = ["XlsxExporter", "XlsxExportOptions"]
