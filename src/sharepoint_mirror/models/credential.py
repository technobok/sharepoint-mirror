"""Credential model: an Entra app registration SharePoint sources sign in with."""

from dataclasses import dataclass
from datetime import UTC, datetime

from sharepoint_mirror.db import get_db, transaction

COLUMNS = "id, name, tenant_id, client_id, client_secret, updated_at, updated_by"


@dataclass
class Credential:
    id: int
    name: str
    tenant_id: str
    client_id: str
    client_secret: str
    updated_at: str
    updated_by: str

    @classmethod
    def from_row(cls, row: tuple) -> Credential:
        return cls(
            id=int(row[0]),
            name=str(row[1]),
            tenant_id=str(row[2]),
            client_id=str(row[3]),
            client_secret=str(row[4]),
            updated_at=str(row[5]),
            updated_by=str(row[6]),
        )

    @classmethod
    def get_by_id(cls, credential_id: int) -> Credential | None:
        row = (
            get_db()
            .execute(f"SELECT {COLUMNS} FROM credential WHERE id = ?", (credential_id,))
            .fetchone()
        )
        return cls.from_row(row) if row else None

    @classmethod
    def get_by_name(cls, name: str) -> Credential | None:
        row = (
            get_db().execute(f"SELECT {COLUMNS} FROM credential WHERE name = ?", (name,)).fetchone()
        )
        return cls.from_row(row) if row else None

    @classmethod
    def get_all(cls) -> list[Credential]:
        rows = get_db().execute(f"SELECT {COLUMNS} FROM credential ORDER BY name").fetchall()
        return [cls.from_row(r) for r in rows]

    @classmethod
    def create(
        cls, name: str, tenant_id: str, client_id: str, client_secret: str, user: str
    ) -> Credential:
        now = datetime.now(UTC).isoformat()
        with transaction() as cursor:
            cursor.execute(
                "INSERT INTO credential (name, tenant_id, client_id, client_secret, "
                "updated_at, updated_by) VALUES (?, ?, ?, ?, ?, ?)",
                (name, tenant_id, client_id, client_secret, now, user),
            )
        created = cls.get_by_name(name)
        assert created is not None
        return created

    def update(
        self, name: str, tenant_id: str, client_id: str, client_secret: str | None, user: str
    ) -> Credential:
        """Change the fields; a None secret keeps the stored one."""
        now = datetime.now(UTC).isoformat()
        secret = self.client_secret if client_secret is None else client_secret
        with transaction() as cursor:
            cursor.execute(
                "UPDATE credential SET name = ?, tenant_id = ?, client_id = ?, "
                "client_secret = ?, updated_at = ?, updated_by = ? WHERE id = ?",
                (name, tenant_id, client_id, secret, now, user, self.id),
            )
        updated = Credential.get_by_id(self.id)
        assert updated is not None
        return updated

    def delete(self) -> None:
        with transaction() as cursor:
            cursor.execute("DELETE FROM credential WHERE id = ?", (self.id,))

    def source_count(self) -> int:
        row = (
            get_db()
            .execute("SELECT COUNT(*) FROM source WHERE credential_id = ?", (self.id,))
            .fetchone()
        )
        return int(row[0]) if row else 0
