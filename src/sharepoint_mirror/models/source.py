"""Source model: what the mirror copies documents from.

A SharePoint source is a site (optionally one library) read with a credential, with its
own path and extension filters; a folder source is a directory under SOURCES_ROOT. The
settings are a JSON object whose keys depend on the kind (see services/sources.py).
"""

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sharepoint_mirror.db import get_db, transaction

KIND_SHAREPOINT = "sharepoint"
KIND_FOLDER = "folder"
KINDS = (KIND_SHAREPOINT, KIND_FOLDER)

COLUMNS = (
    "id, key, kind, name, enabled, credential_id, settings, last_sync_at, last_error, "
    "updated_at, updated_by"
)


@dataclass
class Source:
    id: int
    key: str
    kind: str
    name: str
    enabled: bool
    credential_id: int | None
    settings: dict = field(default_factory=dict)
    last_sync_at: str | None = None
    last_error: str | None = None
    updated_at: str = ""
    updated_by: str = ""

    @classmethod
    def from_row(cls, row: tuple) -> Source:
        return cls(
            id=int(row[0]),
            key=str(row[1]),
            kind=str(row[2]),
            name=str(row[3]),
            enabled=bool(row[4]),
            credential_id=int(row[5]) if row[5] is not None else None,
            settings=json.loads(row[6] or "{}"),
            last_sync_at=row[7],
            last_error=row[8],
            updated_at=str(row[9]),
            updated_by=str(row[10]),
        )

    def setting(self, name: str, default: str = "") -> str:
        value = self.settings.get(name, default)
        return value if isinstance(value, str) else default

    def flag(self, name: str) -> bool:
        return bool(self.settings.get(name, False))

    @classmethod
    def get_by_id(cls, source_id: int) -> Source | None:
        row = (
            get_db().execute(f"SELECT {COLUMNS} FROM source WHERE id = ?", (source_id,)).fetchone()
        )
        return cls.from_row(row) if row else None

    @classmethod
    def get_by_key(cls, key: str) -> Source | None:
        row = get_db().execute(f"SELECT {COLUMNS} FROM source WHERE key = ?", (key,)).fetchone()
        return cls.from_row(row) if row else None

    @classmethod
    def get_all(cls, enabled_only: bool = False) -> list[Source]:
        where = " WHERE enabled = 1" if enabled_only else ""
        rows = get_db().execute(f"SELECT {COLUMNS} FROM source{where} ORDER BY name").fetchall()
        return [cls.from_row(r) for r in rows]

    @classmethod
    def count(cls) -> int:
        row = get_db().execute("SELECT COUNT(*) FROM source").fetchone()
        return int(row[0]) if row else 0

    @classmethod
    def create(
        cls,
        key: str,
        kind: str,
        name: str,
        settings: dict,
        user: str,
        credential_id: int | None = None,
        enabled: bool = True,
    ) -> Source:
        now = datetime.now(UTC).isoformat()
        with transaction() as cursor:
            cursor.execute(
                "INSERT INTO source (key, kind, name, enabled, credential_id, settings, "
                "updated_at, updated_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (key, kind, name, int(enabled), credential_id, json.dumps(settings), now, user),
            )
        created = cls.get_by_key(key)
        assert created is not None
        return created

    def update(
        self,
        name: str,
        settings: dict,
        credential_id: int | None,
        enabled: bool,
        user: str,
    ) -> Source:
        now = datetime.now(UTC).isoformat()
        with transaction() as cursor:
            cursor.execute(
                "UPDATE source SET name = ?, settings = ?, credential_id = ?, enabled = ?, "
                "updated_at = ?, updated_by = ? WHERE id = ?",
                (name, json.dumps(settings), credential_id, int(enabled), now, user, self.id),
            )
        updated = Source.get_by_id(self.id)
        assert updated is not None
        return updated

    def record_sync(self, error: str | None) -> None:
        """Note the end of this source's part of a sync, and its error if it failed."""
        with transaction() as cursor:
            cursor.execute(
                "UPDATE source SET last_sync_at = ?, last_error = ? WHERE id = ?",
                (datetime.now(UTC).isoformat(), error, self.id),
            )

    def drive_ids(self) -> list[str]:
        rows = get_db().execute("SELECT id FROM drive WHERE source_id = ?", (self.id,)).fetchall()
        return [str(r[0]) for r in rows]
