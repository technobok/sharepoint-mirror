"""Folder model: SharePoint folders, kept so document paths can be rebuilt by parent id."""

from dataclasses import dataclass
from datetime import UTC, datetime

from sharepoint_mirror.db import get_db, transaction

# Column list shared by every SELECT, in the order from_row() expects.
_COLUMNS = (
    "id, sharepoint_item_id, sharepoint_drive_id, parent_item_id, name, path, "
    "is_root, is_deleted, deleted_at, created_at, updated_at"
)


@dataclass
class Folder:
    """A SharePoint folder; the drive's root folder has path "/"."""

    id: int
    sharepoint_item_id: str
    sharepoint_drive_id: str
    parent_item_id: str | None
    name: str
    path: str
    is_root: bool
    is_deleted: bool
    deleted_at: str | None
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: tuple) -> Folder:
        """Create a Folder from a database row."""
        return cls(
            id=row[0],
            sharepoint_item_id=row[1],
            sharepoint_drive_id=row[2],
            parent_item_id=row[3],
            name=row[4],
            path=row[5],
            is_root=bool(row[6]),
            is_deleted=bool(row[7]),
            deleted_at=row[8],
            created_at=row[9],
            updated_at=row[10],
        )

    @classmethod
    def get_by_item_id(cls, sharepoint_item_id: str, sharepoint_drive_id: str) -> Folder | None:
        """Get a folder by SharePoint item ID and drive ID."""
        cursor = get_db().cursor()
        cursor.execute(
            f"SELECT {_COLUMNS} FROM folder "
            "WHERE sharepoint_item_id = ? AND sharepoint_drive_id = ?",
            (sharepoint_item_id, sharepoint_drive_id),
        )
        row = cursor.fetchone()
        return cls.from_row(row) if row else None

    @classmethod
    def get_by_drive(cls, drive_id: str, include_deleted: bool = False) -> list[Folder]:
        """Every folder of a drive."""
        query = f"SELECT {_COLUMNS} FROM folder WHERE sharepoint_drive_id = ?"
        if not include_deleted:
            query += " AND is_deleted = 0"
        cursor = get_db().cursor()
        cursor.execute(query + " ORDER BY path", (drive_id,))
        return [cls.from_row(row) for row in cursor.fetchall()]

    @classmethod
    def upsert(
        cls,
        sharepoint_item_id: str,
        sharepoint_drive_id: str,
        parent_item_id: str | None,
        name: str,
        is_root: bool,
    ) -> None:
        """Record a folder as seen in the delta feed, reviving it if it was deleted.

        The path is not known until the whole chain is in place; rebuild_paths() sets it.
        """
        now = datetime.now(UTC).isoformat()
        with transaction() as cursor:
            cursor.execute(
                """
                INSERT INTO folder (
                    sharepoint_item_id, sharepoint_drive_id, parent_item_id, name, path,
                    is_root, is_deleted, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
                ON CONFLICT(sharepoint_item_id, sharepoint_drive_id) DO UPDATE SET
                    parent_item_id = excluded.parent_item_id,
                    name = excluded.name,
                    is_root = excluded.is_root,
                    is_deleted = 0,
                    deleted_at = NULL,
                    updated_at = excluded.updated_at
                """,
                (
                    sharepoint_item_id,
                    sharepoint_drive_id,
                    parent_item_id,
                    name,
                    "/" if is_root else "",
                    1 if is_root else 0,
                    now,
                    now,
                ),
            )

    @classmethod
    def rebuild_paths(cls, drive_id: str) -> dict[str, str]:
        """Recompute every live folder's path from the parent chain and store the changes.

        Returns the path of every folder whose chain reaches the root, by item id.
        """
        folders = cls.get_by_drive(drive_id)
        paths = folder_paths({f.sharepoint_item_id: f for f in folders})
        now = datetime.now(UTC).isoformat()
        changed = [
            (paths[f.sharepoint_item_id], now, f.id)
            for f in folders
            if f.sharepoint_item_id in paths and paths[f.sharepoint_item_id] != f.path
        ]
        if changed:
            with transaction() as cursor:
                cursor.executemany(
                    "UPDATE folder SET path = ?, updated_at = ? WHERE id = ?", changed
                )
        return paths

    @classmethod
    def soft_delete_subtree(cls, sharepoint_item_id: str, drive_id: str) -> list[str]:
        """Mark a folder and every folder beneath it deleted; returns their item ids."""
        children: dict[str, list[str]] = {}
        for f in cls.get_by_drive(drive_id):
            if f.parent_item_id:
                children.setdefault(f.parent_item_id, []).append(f.sharepoint_item_id)
        subtree = [sharepoint_item_id]
        for item_id in subtree:  # grows as it is walked
            subtree.extend(children.get(item_id, []))
        now = datetime.now(UTC).isoformat()
        with transaction() as cursor:
            cursor.executemany(
                "UPDATE folder SET is_deleted = 1, deleted_at = ?, updated_at = ? "
                "WHERE sharepoint_item_id = ? AND sharepoint_drive_id = ?",
                [(now, now, item_id, drive_id) for item_id in subtree],
            )
        return subtree


def folder_paths(folders: dict[str, Folder]) -> dict[str, str]:
    """The path of each folder whose parent chain reaches the root, by item id.

    A folder under a parent that is unknown (not yet seen, or deleted) or in a cycle
    gets no path.
    """
    paths: dict[str, str] = {}

    def resolve(item_id: str, seen: set[str]) -> str | None:
        if item_id in paths:
            return paths[item_id]
        folder = folders.get(item_id)
        if folder is None or item_id in seen:
            return None
        if folder.is_root:
            paths[item_id] = "/"
            return "/"
        if folder.parent_item_id is None:
            return None
        parent = resolve(folder.parent_item_id, seen | {item_id})
        if parent is None:
            return None
        paths[item_id] = join_path(parent, folder.name)
        return paths[item_id]

    for item_id in folders:
        resolve(item_id, set())
    return paths


def join_path(folder_path: str, name: str) -> str:
    """A child's path: "/" + "a" is "/a", "/a" + "b" is "/a/b"."""
    return f"{folder_path.rstrip('/')}/{name}"
