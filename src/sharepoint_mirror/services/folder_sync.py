"""Sync a folder source: the files of a directory under SOURCES_ROOT.

Each regular file is a document whose item id is its path relative to the folder, so a
rename is a removal and an addition. A file is read again only when its size or modified
time changed, and stored again only when its content did. Files gone from the folder are
removed; files back again are restored.

An optional ``manifest.json`` at the folder's top level gives files their link on the site
they came from (the document's web_url, which Clara's citations open):

    {"files": {"Procedures/QP-01 Control of documents.pdf": {"url": "https://..."}}}

Keys are paths relative to the folder, "/"-separated, case-sensitive. Only http(s) links are
taken; others are ignored and logged. The manifest itself is never a document.

A missing folder, a folder without a single file, or a manifest that cannot be read stops
the source's sync with an error before anything changes: an unmounted share must not empty
the repository.
"""

import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import magic

from sharepoint_mirror.models import Document, Drive, Source, SyncEvent, SyncRun
from sharepoint_mirror.services.sources import folder_path
from sharepoint_mirror.services.storage import StorageService
from sharepoint_mirror.services.sync import SourceFilters, SyncStats

logger = logging.getLogger(__name__)

MANIFEST = "manifest.json"


class FolderSourceError(RuntimeError):
    """The folder cannot be read as it should be; nothing was changed."""


@dataclass(frozen=True)
class FolderFile:
    item_id: str  # the path relative to the folder, "/"-separated
    full_path: Path
    size: int
    modified_at: str  # ISO 8601 UTC of the file's mtime

    @property
    def name(self) -> str:
        return self.item_id.rsplit("/", 1)[-1]

    @property
    def path(self) -> str:
        return "/" + self.item_id


def drive_id_of(source: Source) -> str:
    """The drive a folder source's documents belong to (one per source)."""
    return f"folder:{source.key}"


def is_web_link(url: object) -> bool:
    return isinstance(url, str) and url.lower().startswith(("https://", "http://"))


def read_manifest(root: Path) -> dict[str, str]:
    """The links the folder's manifest gives, by relative path; {} without a manifest."""
    path = root / MANIFEST
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise FolderSourceError(f"{MANIFEST} cannot be read: {e}") from None
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        raise FolderSourceError(f'{MANIFEST} has no "files" object')
    links: dict[str, str] = {}
    for rel, entry in files.items():
        url = entry.get("url") if isinstance(entry, dict) else None
        if url is None:
            continue
        if not is_web_link(url):
            logger.warning(
                "%s: ignoring the link of %s (not http or https): %r", MANIFEST, rel, url
            )
            continue
        links[str(rel).strip("/")] = url
    return links


def walk(root: Path) -> list[FolderFile]:
    """Every regular file under ``root`` but the manifest and hidden files (dot names), in
    path order. Symbolic links are not followed: they could reach outside the folder."""
    found: list[FolderFile] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for filename in sorted(filenames):
            full = Path(dirpath) / filename
            rel = full.relative_to(root).as_posix()
            if filename.startswith(".") or rel == MANIFEST or full.is_symlink():
                continue
            if not full.is_file():
                continue
            stat = full.stat()
            modified = datetime.fromtimestamp(stat.st_mtime, UTC).isoformat()
            found.append(FolderFile(rel, full, stat.st_size, modified))
    return found


class FolderSync(SourceFilters):
    """Syncs one folder source."""

    def __init__(self, source: Source, storage_service: StorageService | None = None):
        super().__init__(source)
        self.storage = storage_service or StorageService()
        self.drive_id = drive_id_of(source)

    def sync_source(
        self,
        sync_run: SyncRun,
        full_sync: bool = False,
        dry_run: bool = False,
        library_name: str | None = None,
    ) -> SyncStats:
        """Bring the source's documents in line with its folder (every file is checked each
        time, so a full sync is the same as any other)."""
        root = folder_path(self.source)
        if not root.is_dir():
            raise FolderSourceError(f"The folder {root} does not exist (is it mounted?)")
        links = read_manifest(root)
        files = walk(root)
        if not files:
            raise FolderSourceError(f"The folder {root} holds no files (is it mounted?)")

        stats = SyncStats()
        if not dry_run:
            Drive.upsert(self.drive_id, self.source.name, None, self.source.id)
        existing = {d.sharepoint_item_id: d for d in Document.get_by_drive(self.drive_id, True)}
        seen: set[str] = set()

        for file in files:
            allowed, reason = self.file_allowed(file.name, file.path, file.size)
            if not allowed:
                logger.debug("Skipping %s: %s", file.path, reason)
                stats.skipped += 1
                continue
            seen.add(file.item_id)
            try:
                self.sync_file(
                    file,
                    existing.get(file.item_id),
                    links.get(file.item_id),
                    sync_run,
                    stats,
                    dry_run,
                )
            except OSError as e:
                message = f"Error reading {file.path}: {e}"
                logger.error(message)
                stats.errors.append(message)
                seen.discard(file.item_id)

        for item_id, doc in existing.items():
            if item_id in seen or doc.is_deleted:
                continue
            logger.info("Removing (gone from the folder): %s", doc.path)
            if not dry_run:
                self.remove(doc, sync_run)
            stats.removed += 1
        return stats

    def sync_file(
        self,
        file: FolderFile,
        doc: Document | None,
        url: str | None,
        sync_run: SyncRun,
        stats: SyncStats,
        dry_run: bool,
    ) -> None:
        if doc is not None and not doc.is_deleted:
            unchanged = (
                doc.file_size == file.size and doc.sharepoint_modified_at == file.modified_at
            )
            if unchanged:
                if (doc.web_url or None) != url:
                    logger.info("Link changed: %s", file.path)
                    if not dry_run:
                        doc.update(web_url=url or "")
                    stats.modified += 1
                else:
                    stats.unchanged += 1
                return
        if dry_run:
            if doc is None or doc.is_deleted:
                stats.added += 1
            else:
                stats.modified += 1
            return

        content = file.full_path.read_bytes()
        stats.bytes_downloaded += len(content)
        new_hash = self.storage.calculate_hash(content)
        old_blob = doc.get_blob() if doc is not None else None

        if doc is not None and not doc.is_deleted and old_blob and old_blob.sha256_hash == new_hash:
            # Touched, not changed: note the new time so it is not read again.
            doc.update(sharepoint_modified_at=file.modified_at, web_url=url or "")
            stats.unchanged += 1
            return

        mime_type = magic.from_buffer(content, mime=True)
        if old_blob is not None and old_blob.sha256_hash == new_hash:
            blob = old_blob  # a restored file that still has its content
        else:
            blob = self.storage.store_content(content, mime_type)

        if doc is None:
            logger.info("Adding: %s", file.path)
            doc = Document.create(
                sharepoint_item_id=file.item_id,
                sharepoint_drive_id=self.drive_id,
                name=file.name,
                path=file.path,
                mime_type=mime_type,
                file_size=len(content),
                web_url=url,
                sharepoint_created_at=file.modified_at,
                sharepoint_modified_at=file.modified_at,
                file_blob_id=blob.id,
            )
            self.event(sync_run, "add", doc, file.path, blob.id, len(content))
            stats.added += 1
            return

        if doc.is_deleted:
            logger.info("Restoring: %s", file.path)
            doc = doc.update(
                mime_type=mime_type,
                file_size=len(content),
                web_url=url or "",
                sharepoint_modified_at=file.modified_at,
                file_blob_id=blob.id,
                is_deleted=False,
            )
            self.event(sync_run, "add", doc, file.path, blob.id, len(content))
            stats.added += 1
            return

        logger.info("Modifying: %s", file.path)
        self.event(sync_run, "modify_remove", doc, doc.path, doc.file_blob_id, doc.file_size)
        doc = doc.update(
            mime_type=mime_type,
            file_size=len(content),
            web_url=url or "",
            sharepoint_modified_at=file.modified_at,
            file_blob_id=blob.id,
        )
        self.event(sync_run, "modify_add", doc, file.path, blob.id, len(content))
        stats.modified += 1

    def remove(self, doc: Document, sync_run: SyncRun) -> None:
        doc.soft_delete()
        self.event(sync_run, "remove", doc, doc.path, doc.file_blob_id, doc.file_size)

    @staticmethod
    def event(
        sync_run: SyncRun,
        event_type: str,
        doc: Document,
        path: str,
        blob_id: int | None,
        size: int | None,
    ) -> None:
        SyncEvent.create(
            sync_run_id=sync_run.id,
            event_type=event_type,
            sharepoint_item_id=doc.sharepoint_item_id,
            name=doc.name,
            path=path,
            document_id=doc.id,
            file_size=size,
            file_blob_id=blob_id,
        )
