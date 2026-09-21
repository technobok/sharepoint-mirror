"""XLSX export helpers."""

import tempfile
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo

from sharepoint_mirror.models import Document, Drive

CATALOG_HEADERS = [
    "Library",
    "Name",
    "Path",
    "MIME Type",
    "File Size",
    "Web URL",
    "Created By",
    "Last Modified By",
    "SP Created",
    "SP Modified",
    "Synced At",
    "QuickXor Hash",
    "SharePoint Item ID",
    "SharePoint Drive ID",
]

CATALOG_COLUMN_WIDTHS = {
    "Library": 24,
    "Name": 40,
    "Path": 50,
    "MIME Type": 28,
    "File Size": 12,
    "Web URL": 50,
    "Created By": 24,
    "Last Modified By": 24,
    "SP Created": 20,
    "SP Modified": 20,
    "Synced At": 20,
    "QuickXor Hash": 32,
    "SharePoint Item ID": 36,
    "SharePoint Drive ID": 36,
}

DEFAULT_COLUMN_WIDTH = 24


def write_xlsx(headers: list[str], rows: list[list[Any]], filename: str) -> str:
    """Write rows to a temp XLSX file, return the path."""
    wb = Workbook()
    ws = wb.active
    ws.title = filename.removesuffix(".xlsx")
    ws.append(headers)
    for row in rows:
        ws.append(row)
    tmp = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
    tmp.close()
    wb.save(tmp.name)
    return tmp.name


def _unique_custom_fields(custom_fields: list[str]) -> list[str]:
    """Drop blank, reserved and case-variant duplicate names.

    Excel table column names must be unique case-insensitively, so fields
    differing only in case share a single column; build_catalog_workbook merges
    their values into it.
    """
    base = {header.lower() for header in CATALOG_HEADERS}
    seen: set[str] = set()
    result: list[str] = []
    for name in custom_fields:
        cleaned = name.strip()
        key = cleaned.lower()
        if not cleaned or key in base or key in seen:
            continue
        seen.add(key)
        result.append(cleaned)
    return result


def build_catalog_workbook(
    docs: list[Document],
    drives: dict[str, Drive],
    custom_fields: list[str] | None = None,
    metadata_by_doc: dict[int, dict[str, list[str]]] | None = None,
) -> Workbook:
    """Build the document catalog workbook, with the data region as an Excel table.

    custom_fields are appended as extra columns, filled from metadata_by_doc
    (document_id -> field name -> values); multi-value fields are joined.
    """
    fields = _unique_custom_fields(custom_fields or [])
    metadata = metadata_by_doc or {}

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Documents"

    headers = CATALOG_HEADERS + fields
    ws.append(headers)

    bold = Font(bold=True)
    for cell in ws[1]:
        cell.font = bold

    for doc in docs:
        drive = drives.get(doc.sharepoint_drive_id)
        row: list[Any] = [
            drive.name if drive else doc.sharepoint_drive_id,
            doc.name,
            doc.path,
            doc.mime_type,
            doc.file_size,
            doc.web_url,
            doc.created_by,
            doc.last_modified_by,
            doc.sharepoint_created_at,
            doc.sharepoint_modified_at,
            doc.synced_at,
            doc.quickxor_hash,
            doc.sharepoint_item_id,
            doc.sharepoint_drive_id,
        ]
        doc_meta = metadata.get(doc.id, {})
        merged: dict[str, list[str]] = {}
        for name, values in doc_meta.items():
            merged.setdefault(name.lower(), []).extend(values)
        for field_name in fields:
            values = merged.get(field_name.lower(), [])
            row.append("; ".join(v for v in values if v is not None) if values else "")
        ws.append(row)

    for index, header in enumerate(headers, start=1):
        ws.column_dimensions[get_column_letter(index)].width = CATALOG_COLUMN_WIDTHS.get(
            header, DEFAULT_COLUMN_WIDTH
        )

    ws.freeze_panes = "A2"

    last_column = get_column_letter(len(headers))
    if docs:
        table = Table(displayName="DocumentCatalog", ref=f"A1:{last_column}{len(docs) + 1}")
        table.tableStyleInfo = TableStyleInfo(
            name="TableStyleMedium9",
            showRowStripes=True,
            showColumnStripes=False,
        )
        ws.add_table(table)
    else:
        # An Excel table needs at least one data row, so an empty catalog keeps
        # a plain filtered header row instead.
        ws.auto_filter.ref = f"A1:{last_column}1"

    return wb
