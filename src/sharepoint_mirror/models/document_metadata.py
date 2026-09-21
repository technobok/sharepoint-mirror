"""Model for custom SharePoint metadata fields (listItem.fields)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sharepoint_mirror.db import get_db, transaction


@dataclass
class DocumentMetadata:
    """A single metadata field value for a document."""

    id: int
    document_id: int
    field_name: str
    field_value: str | None

    @staticmethod
    def from_row(row: tuple) -> DocumentMetadata:
        return DocumentMetadata(
            id=row[0],
            document_id=row[1],
            field_name=row[2],
            field_value=row[3],
        )

    @staticmethod
    def replace_for_document(document_id: int, fields: dict[str, Any]) -> None:
        """Replace all metadata for a document with new fields.

        Handles multi-value fields (lists) by inserting one row per value.
        Non-string scalar values are converted to strings.
        """
        with transaction() as cursor:
            cursor.execute("DELETE FROM document_metadata WHERE document_id = ?", (document_id,))
            for name, value in fields.items():
                if isinstance(value, list):
                    for v in value:
                        cursor.execute(
                            "INSERT OR IGNORE INTO document_metadata "
                            "(document_id, field_name, field_value) VALUES (?, ?, ?)",
                            (document_id, name, str(v) if v is not None else None),
                        )
                else:
                    cursor.execute(
                        "INSERT OR IGNORE INTO document_metadata "
                        "(document_id, field_name, field_value) VALUES (?, ?, ?)",
                        (document_id, name, str(value) if value is not None else None),
                    )

    @staticmethod
    def get_for_document(document_id: int) -> dict[str, list[str]]:
        """Get all metadata for a document as field_name -> list of values."""
        db = get_db()
        rows = db.execute(
            "SELECT field_name, field_value FROM document_metadata "
            "WHERE document_id = ? ORDER BY field_name, field_value",
            (document_id,),
        ).fetchall()
        result: dict[str, list[str]] = {}
        for name, value in rows:
            # field_value is nullable: set_for_document stores NULL for a column
            # the document has no value for. Those carry no information, and
            # passing one through would render as the string "None".
            if value is None:
                continue
            result.setdefault(str(name), []).append(str(value))
        return result

    @staticmethod
    def get_for_documents(
        field_names: list[str] | None = None,
    ) -> dict[int, dict[str, list[str]]]:
        """Get metadata for all documents as document_id -> field_name -> values.

        A single query, unlike calling get_for_document() per document. When
        field_names is given, only those fields are returned, matched
        case-insensitively but keyed by the requested spelling so callers can
        index the result with the names they passed in.
        """
        db = get_db()
        sql = (
            "SELECT document_id, field_name, field_value FROM document_metadata "
            "ORDER BY document_id, field_name, field_value"
        )
        params: tuple[str, ...] = ()
        wanted: dict[str, str] = {}
        if field_names is not None:
            if not field_names:
                return {}
            wanted = {name.lower(): name for name in field_names}
            placeholders = ", ".join("?" for _ in wanted)
            sql = (
                "SELECT document_id, field_name, field_value FROM document_metadata "
                f"WHERE LOWER(field_name) IN ({placeholders}) "
                "ORDER BY document_id, field_name, field_value"
            )
            params = tuple(wanted)

        rows = db.execute(sql, params).fetchall()
        result: dict[int, dict[str, list[str]]] = {}
        for document_id, name, value in rows:
            # field_value is nullable and carries no information when NULL;
            # passing one through would render as the string "None".
            if document_id is None or value is None:
                continue
            key = wanted.get(str(name).lower(), str(name)) if wanted else str(name)
            result.setdefault(int(document_id), {}).setdefault(key, []).append(str(value))
        return result

    @staticmethod
    def delete_for_document(document_id: int) -> None:
        """Delete all metadata for a document."""
        with transaction() as cursor:
            cursor.execute("DELETE FROM document_metadata WHERE document_id = ?", (document_id,))

    @staticmethod
    def get_all_field_names() -> list[str]:
        """Get all distinct field names across all documents."""
        db = get_db()
        rows = db.execute(
            "SELECT DISTINCT field_name FROM document_metadata ORDER BY field_name"
        ).fetchall()
        return [str(row[0]) for row in rows]
