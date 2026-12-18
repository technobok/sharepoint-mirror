"""Sync: every enabled source's documents into the mirror.

SyncRunner runs one sync over the enabled sources (or one of them), each in isolation: a
source that fails is recorded on it and in the run, and the others go on. SyncService syncs
one SharePoint source through Graph's delta feed.
"""

import logging
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import PurePosixPath

import magic
from flask import current_app

from sharepoint_mirror.models import (
    DeltaToken,
    Document,
    DocumentMetadata,
    Drive,
    FileBlob,
    Folder,
    Source,
    SyncEvent,
    SyncRun,
)
from sharepoint_mirror.models.folder import join_path
from sharepoint_mirror.models.source import KIND_FOLDER, KIND_SHAREPOINT
from sharepoint_mirror.quickxorhash import quickxorhash
from sharepoint_mirror.services.sharepoint import (
    DeltaTokenExpired,
    DriveItem,
    ItemNotFound,
    SharePointClient,
)
from sharepoint_mirror.services.sharepoint import (
    Drive as SharePointDrive,
)
from sharepoint_mirror.services.storage import StorageService

logger = logging.getLogger(__name__)


@dataclass
class SyncStats:
    """Statistics for a sync operation."""

    added: int = 0
    modified: int = 0
    removed: int = 0
    unchanged: int = 0
    skipped: int = 0
    bytes_downloaded: int = 0
    errors: list[str] = field(default_factory=list)

    def add(self, other: SyncStats) -> None:
        self.added += other.added
        self.modified += other.modified
        self.removed += other.removed
        self.unchanged += other.unchanged
        self.skipped += other.skipped
        self.bytes_downloaded += other.bytes_downloaded
        self.errors.extend(other.errors)


class SourceFilters:
    """A source's own filters (extensions, include paths, path patterns) and the global size
    limit (Admin > Settings), shared by every kind of source."""

    def __init__(self, source: Source):
        self.source = source
        self.include_extensions = self._parse_extensions(source.setting("include_extensions"))
        self.exclude_extensions = self._parse_extensions(source.setting("exclude_extensions"))
        self.include_paths = self._parse_include_paths(source.setting("include_paths"))
        self.path_patterns = self._parse_path_patterns(source.setting("path_patterns"))
        self.max_file_size = current_app.config.get("SYNC_MAX_FILE_SIZE_MB", 100) * 1024 * 1024
        self.exclude_metadata_fields = self._parse_exclude_metadata_fields(
            current_app.config.get("SYNC_EXCLUDE_METADATA_FIELDS", "")
        )

    # Known noisy internal SharePoint fields excluded by default
    DEFAULT_EXCLUDE_METADATA_FIELDS = {
        "_ComplianceFlags",
        "_ComplianceTag",
        "_ComplianceTagWrittenTime",
        "_ComplianceTagUserId",
        "_IpLabelId",
        "_IpLabelHash",
        "MediaServiceFastMetadata",
        "MediaServiceMetadata",
        "MediaServiceAutoTags",
        "MediaServiceOCR",
        "MediaServiceGenerationTime",
        "MediaServiceEventHashCode",
    }

    def _parse_exclude_metadata_fields(self, value: str) -> set[str]:
        """Parse SYNC_EXCLUDE_METADATA_FIELDS into a set. Merges with defaults."""
        configured = {f.strip() for f in value.split(",") if f.strip()} if value else set()
        return self.DEFAULT_EXCLUDE_METADATA_FIELDS | configured

    def _parse_extensions(self, ext_string: str) -> set[str]:
        """Parse comma-separated extensions string."""
        if not ext_string:
            return set()
        return {ext.strip().lower() for ext in ext_string.split(",") if ext.strip()}

    def _parse_multiline(self, value: str) -> list[str]:
        """Split a multi-line config value into trimmed, non-empty lines."""
        return [line.strip() for line in value.splitlines() if line.strip()]

    def _parse_include_paths(self, value: str) -> list[str]:
        """Parse SYNC_INCLUDE_PATHS into normalized path prefixes."""
        paths = self._parse_multiline(value)
        # Normalize: strip trailing slashes, ensure leading slash
        result = []
        for p in paths:
            p = p.rstrip("/")
            if not p.startswith("/"):
                p = "/" + p
            result.append(p)
        return result

    def _parse_path_patterns(self, value: str) -> list[tuple[bool, str]]:
        """
        Parse SYNC_PATH_PATTERNS into (is_include, pattern) tuples.

        Patterns prefixed with ! are exclusions; others are inclusions.
        """
        lines = self._parse_multiline(value)
        result = []
        for line in lines:
            if line.startswith("!"):
                result.append((False, line[1:].strip()))
            else:
                result.append((True, line))
        return result

    def _matches_include_paths(self, item_path: str) -> bool:
        """
        Check if item_path falls under any configured include path prefix.

        Boundary-aware: /Projects/Active matches /Projects/Active/file.pdf
        but not /Projects/ActiveOld/file.pdf.

        Returns True if no include paths are configured (i.e. no filtering).
        """
        if not self.include_paths:
            return True
        for prefix in self.include_paths:
            if item_path == prefix or item_path.startswith(prefix + "/"):
                return True
        return False

    def _matches_path_patterns(self, item_path: str) -> tuple[bool, str]:
        """
        Evaluate item_path against configured glob patterns (first-match-wins).

        Returns (should_include, reason).
        If only exclude patterns exist, default is include.
        If any include patterns exist, default is exclude.
        """
        if not self.path_patterns:
            return True, ""

        name = PurePosixPath(item_path).name

        for is_include, pattern in self.path_patterns:
            # Support ** recursive globs via PurePosixPath.match
            if "**" in pattern or "/" in pattern:
                matched = PurePosixPath(item_path).match(pattern)
            else:
                # Simple filename pattern (e.g. *.pdf)
                matched = fnmatch(name, pattern)

            if matched:
                if is_include:
                    return True, ""
                return False, f"excluded by pattern !{pattern}"

        # Default: if any include patterns exist, items not matching anything are excluded
        has_includes = any(inc for inc, _ in self.path_patterns)
        if has_includes:
            return False, "no include pattern matched"
        return True, ""

    def _in_scope(self, item_path: str) -> bool:
        """Whether a path passes both INCLUDE_PATHS and PATH_PATTERNS."""
        return self._matches_include_paths(item_path) and self._matches_path_patterns(item_path)[0]

    def _should_process_file(self, item: DriveItem) -> tuple[bool, str]:
        """Check if a file should be processed. Returns (should_process, reason)."""
        if item.is_folder:
            return False, "folder"
        return self.file_allowed(item.name, item.path, item.size)

    def file_allowed(self, name: str, path: str, size: int | None) -> tuple[bool, str]:
        """Whether a file passes the size limit and the source's filters, and why not."""
        # Check size
        if size and size > self.max_file_size:
            return False, f"size exceeds {self.max_file_size // (1024 * 1024)}MB"

        # Check include paths
        if not self._matches_include_paths(path):
            return False, "path not in include paths"

        # Check path patterns
        pattern_ok, pattern_reason = self._matches_path_patterns(path)
        if not pattern_ok:
            return False, pattern_reason

        # Check extension filters
        name_lower = name.lower()
        if self.include_extensions:
            if not any(name_lower.endswith(ext) for ext in self.include_extensions):
                return False, "extension not in include list"

        if self.exclude_extensions:
            if any(name_lower.endswith(ext) for ext in self.exclude_extensions):
                return False, "extension in exclude list"

        return True, ""


class SyncService(SourceFilters):
    """Syncs one SharePoint source: its site's libraries, through Graph's delta feed."""

    def __init__(
        self,
        source: Source,
        sharepoint_client: SharePointClient | None = None,
        storage_service: StorageService | None = None,
    ):
        """A sync of ``source``, signed in with its credential unless a client is given."""
        from sharepoint_mirror.services.sources import client_for

        super().__init__(source)
        self.sharepoint = sharepoint_client or client_for(source)
        self.storage = storage_service or StorageService()
        self.metadata_only = source.flag("metadata_only")
        self.verify_quickxor = current_app.config.get("SYNC_VERIFY_QUICKXOR_HASH", False)

    def sync_source(
        self,
        sync_run: SyncRun,
        full_sync: bool = False,
        dry_run: bool = False,
        library_name: str | None = None,
    ) -> SyncStats:
        """Sync this source's libraries (``library_name``, else its own setting, else all)."""
        stats = SyncStats()
        library_name = library_name or self.source.setting("library")
        if library_name:
            drive = self.sharepoint.get_drive_by_name(library_name)
            if not drive:
                raise ValueError(f"Document library not found: {library_name}")
            drives = [drive]
        else:
            drives = self.sharepoint.get_drives()

        for drive in drives:
            owner = Drive.get_by_id(drive.id)
            if owner is not None and owner.source_id not in (None, self.source.id):
                raise ValueError(
                    f"Library {drive.name} belongs to another source; a library can be "
                    "mirrored by one source only."
                )

        if full_sync and not dry_run:
            for drive in drives:
                DeltaToken.delete_by_drive_id(drive.id)

        logger.info(f"Syncing {self.source.key}: {len(drives)} drive(s)")
        for drive in drives:
            drive_stats = self._sync_drive(drive=drive, sync_run=sync_run, dry_run=dry_run)
            stats.add(drive_stats)
        return stats

    def _sync_drive(
        self,
        drive: SharePointDrive,
        sync_run: SyncRun,
        dry_run: bool = False,
    ) -> SyncStats:
        """Sync a single drive."""
        stats = SyncStats()
        drive_id = drive.id

        logger.info(f"Syncing drive: {drive.name} ({drive_id})")

        if not dry_run:
            Drive.upsert(drive_id, drive.name, drive.web_url, self.source.id)

        # Get delta token
        delta_token = DeltaToken.get_by_drive_id(drive_id)
        delta_link = delta_token.delta_link if delta_token else None

        # Get changes from SharePoint
        try:
            items, new_delta_link = self.sharepoint.get_drive_items_delta(drive_id, delta_link)
        except DeltaTokenExpired:
            # The stored delta link is no longer usable; start over from a full
            # enumeration. Graph only returns live items in that case, so any
            # deletions missed in the gap are caught by the metadata refresh.
            logger.warning("Delta token expired for drive %s, re-enumerating", drive.name)
            if not dry_run:
                DeltaToken.delete_by_drive_id(drive_id)
            items, new_delta_link = self.sharepoint.get_drive_items_delta(drive_id, None)

        logger.info(f"Received {len(items)} items from delta query")

        # Folders first, so each file's path can be built from its parent's.
        if dry_run:
            folder_paths = {f.sharepoint_item_id: f.path for f in Folder.get_by_drive(drive_id)}
        else:
            folder_paths = self._sync_folders(items, drive_id, sync_run, stats)

        for item in items:
            if not item.is_deleted and not item.is_folder and item.parent_id in folder_paths:
                item.path = join_path(folder_paths[item.parent_id], item.name)
            try:
                self._process_item(
                    item=item,
                    drive_id=drive_id,
                    sync_run=sync_run,
                    stats=stats,
                    dry_run=dry_run,
                )
            except Exception as e:
                error_msg = f"Error processing {item.path}: {e}"
                logger.error(error_msg)
                stats.errors.append(error_msg)

        # Renaming or moving a folder does not bring its files back through delta.
        if not dry_run:
            self._rebase_paths(drive_id, folder_paths, sync_run, stats)

        # Save new delta token
        if not dry_run and new_delta_link:
            DeltaToken.upsert(drive_id, new_delta_link)

        return stats

    def _process_item(
        self,
        item: DriveItem,
        drive_id: str,
        sync_run: SyncRun,
        stats: SyncStats,
        dry_run: bool = False,
    ) -> None:
        """Process a single drive item."""
        # Get existing document (composite key lookup)
        existing = Document.get_by_item_id(item.id, drive_id)

        # Handle deletion
        if item.is_deleted:
            if Folder.get_by_item_id(item.id, drive_id) is not None:
                return  # already handled by _sync_folders
            if existing and not existing.is_deleted:
                logger.info(f"Removing: {existing.path}")
                if not dry_run:
                    existing.soft_delete()
                    SyncEvent.create(
                        sync_run_id=sync_run.id,
                        event_type="remove",
                        sharepoint_item_id=item.id,
                        name=existing.name,
                        path=existing.path,
                        document_id=existing.id,
                        file_size=existing.file_size,
                        file_blob_id=existing.file_blob_id,
                    )
                stats.removed += 1
            return

        # Skip folders
        if item.is_folder:
            return

        # Record the containing folder, which full syncs fill in for older rows.
        if (
            existing
            and not dry_run
            and item.parent_id
            and existing.parent_item_id != item.parent_id
        ):
            existing = existing.update(parent_item_id=item.parent_id)

        # Determine if the item is within configured paths
        item_in_scope = self._in_scope(item.path)

        # Handle existing document that moved out of scope
        if existing and not existing.is_deleted and not item_in_scope:
            logger.info(f"Removing (moved out of scope): {existing.path}")
            if not dry_run:
                existing.soft_delete()
                SyncEvent.create(
                    sync_run_id=sync_run.id,
                    event_type="remove",
                    sharepoint_item_id=item.id,
                    name=existing.name,
                    path=existing.path,
                    document_id=existing.id,
                    file_size=existing.file_size,
                    file_blob_id=existing.file_blob_id,
                )
            stats.removed += 1
            return

        # Check full eligibility (size, extensions, etc.) for in-scope items
        should_process, skip_reason = self._should_process_file(item)
        if not should_process:
            logger.debug(f"Skipping {item.path}: {skip_reason}")
            stats.skipped += 1
            return

        # Handle a previously deleted document that reappeared in SharePoint.
        # It cannot be re-created: (sharepoint_item_id, sharepoint_drive_id) is
        # unique, so the existing row is revived in place.
        if existing and existing.is_deleted:
            logger.info(f"Restoring: {item.path}")
            if not dry_run:
                self._restore_document(existing, item, sync_run, stats)
            else:
                stats.added += 1
            return

        # Handle new file
        if not existing:
            logger.info(f"Adding: {item.path}")
            if not dry_run:
                self._add_document(item, drive_id, sync_run, stats)
            else:
                stats.added += 1
            return

        # Detect path change (rename or move)
        if existing.path != item.path:
            logger.info(f"Path changed: {existing.path} -> {item.path}")
            if not dry_run:
                # Emit remove for old path, add for new path
                SyncEvent.create(
                    sync_run_id=sync_run.id,
                    event_type="modify_remove",
                    sharepoint_item_id=item.id,
                    name=existing.name,
                    path=existing.path,
                    document_id=existing.id,
                    file_size=existing.file_size,
                    file_blob_id=existing.file_blob_id,
                )
                SyncEvent.create(
                    sync_run_id=sync_run.id,
                    event_type="modify_add",
                    sharepoint_item_id=item.id,
                    name=item.name,
                    path=item.path,
                    document_id=existing.id,
                    file_size=existing.file_size,
                    file_blob_id=existing.file_blob_id,
                )
                existing.update(
                    name=item.name,
                    path=item.path,
                    web_url=item.web_url,
                    last_modified_by=item.last_modified_by,
                    sharepoint_modified_at=item.modified_at,
                )
            stats.modified += 1
            # If content also changed, fall through to the modification check
            if existing.sharepoint_modified_at == item.modified_at:
                return

        # Handle existing file - check if modified
        if existing.sharepoint_modified_at != item.modified_at:
            logger.info(f"Modifying: {item.path}")
            if not dry_run:
                self._update_document(existing, item, sync_run, stats)
            else:
                stats.modified += 1
            return

        # No changes
        stats.unchanged += 1

    def _sync_folders(
        self,
        items: list[DriveItem],
        drive_id: str,
        sync_run: SyncRun,
        stats: SyncStats,
    ) -> dict[str, str]:
        """Record the feed's folders, remove deleted ones with their contents, rebuild paths.

        Returns the path of every live folder whose chain reaches the root, by item id.
        A deleted item carries no folder facet, so a deletion is a folder's when its id
        is a known folder.
        """
        for item in items:
            if item.is_folder and not item.is_deleted:
                Folder.upsert(item.id, drive_id, item.parent_id, item.name, item.is_root)

        for item in items:
            if not item.is_deleted:
                continue
            folder = Folder.get_by_item_id(item.id, drive_id)
            if folder is None or folder.is_deleted:
                continue
            logger.info(f"Removing folder: {folder.path}")
            subtree = set(Folder.soft_delete_subtree(item.id, drive_id))
            for doc in Document.get_by_drive(drive_id):
                if doc.parent_item_id in subtree:
                    logger.info(f"Removing (folder deleted): {doc.path}")
                    self._remove_document(doc, sync_run)
                    stats.removed += 1

        return Folder.rebuild_paths(drive_id)

    def _rebase_paths(
        self,
        drive_id: str,
        folder_paths: dict[str, str],
        sync_run: SyncRun,
        stats: SyncStats,
    ) -> None:
        """Bring every live document's path in line with its folder's current path.

        A renamed or moved folder comes through delta alone, so its files are moved
        here: logged like a rename, or removed when the new path is out of scope.
        """
        for doc in Document.get_by_drive(drive_id):
            if doc.parent_item_id not in folder_paths:
                continue
            path = join_path(folder_paths[doc.parent_item_id], doc.name)
            if path == doc.path:
                continue
            if not self._in_scope(path):
                logger.info(f"Removing (folder moved out of scope): {doc.path}")
                self._remove_document(doc, sync_run)
                stats.removed += 1
                continue
            logger.info(f"Path changed with its folder: {doc.path} -> {path}")
            SyncEvent.create(
                sync_run_id=sync_run.id,
                event_type="modify_remove",
                sharepoint_item_id=doc.sharepoint_item_id,
                name=doc.name,
                path=doc.path,
                document_id=doc.id,
                file_size=doc.file_size,
                file_blob_id=doc.file_blob_id,
            )
            SyncEvent.create(
                sync_run_id=sync_run.id,
                event_type="modify_add",
                sharepoint_item_id=doc.sharepoint_item_id,
                name=doc.name,
                path=path,
                document_id=doc.id,
                file_size=doc.file_size,
                file_blob_id=doc.file_blob_id,
            )
            doc.update(path=path)
            stats.modified += 1

    def _remove_document(self, doc: Document, sync_run: SyncRun) -> None:
        """Soft-delete a document and log its removal."""
        doc.soft_delete()
        SyncEvent.create(
            sync_run_id=sync_run.id,
            event_type="remove",
            sharepoint_item_id=doc.sharepoint_item_id,
            name=doc.name,
            path=doc.path,
            document_id=doc.id,
            file_size=doc.file_size,
            file_blob_id=doc.file_blob_id,
        )

    def _sync_metadata(
        self, document_id: int, drive_id: str, item_id: str, raise_missing: bool = False
    ) -> None:
        """Fetch listItem.fields from SharePoint and store as document metadata.

        With raise_missing, a 404 propagates as ItemNotFound instead of being
        logged: the metadata refresh turns that into a soft delete, while the
        regular sync paths keep treating it as a non-fatal warning.
        """
        try:
            fields = self.sharepoint.get_item_fields(drive_id, item_id)
            filtered = {k: v for k, v in fields.items() if k not in self.exclude_metadata_fields}
            DocumentMetadata.replace_for_document(document_id, filtered)
        except ItemNotFound:
            if raise_missing:
                raise
            logger.warning("Item %s not found while fetching metadata", item_id)
        except Exception as e:
            logger.warning("Failed to fetch metadata for item %s: %s", item_id, e)

    def _add_document(
        self,
        item: DriveItem,
        drive_id: str,
        sync_run: SyncRun,
        stats: SyncStats,
    ) -> None:
        """Add a new document."""
        if self.metadata_only:
            doc = Document.create(
                sharepoint_item_id=item.id,
                sharepoint_drive_id=drive_id,
                name=item.name,
                path=item.path,
                mime_type=item.mime_type,
                file_size=item.size,
                web_url=item.web_url,
                created_by=item.created_by,
                last_modified_by=item.last_modified_by,
                sharepoint_created_at=item.created_at,
                sharepoint_modified_at=item.modified_at,
                quickxor_hash=item.quickxor_hash,
                file_blob_id=None,
                parent_item_id=item.parent_id,
            )
            SyncEvent.create(
                sync_run_id=sync_run.id,
                event_type="add",
                sharepoint_item_id=item.id,
                name=item.name,
                path=item.path,
                document_id=doc.id,
                file_size=item.size,
                file_blob_id=None,
            )
            self._sync_metadata(doc.id, drive_id, item.id)
            stats.added += 1
            return

        # Download content
        if item.download_url:
            content = self.sharepoint.download_file_by_url(item.download_url)
        else:
            content = self.sharepoint.download_file(drive_id, item.id)

        stats.bytes_downloaded += len(content)

        # Detect MIME type
        mime_type = item.mime_type or magic.from_buffer(content, mime=True)

        # Verify quickXorHash if enabled
        if self.verify_quickxor and item.quickxor_hash:
            computed = quickxorhash(content)
            if computed != item.quickxor_hash:
                logger.warning(
                    "QuickXorHash mismatch for %s: expected %s, got %s",
                    item.path,
                    item.quickxor_hash,
                    computed,
                )

        # Store blob
        blob = self.storage.store_content(content, mime_type)

        # Create document record
        doc = Document.create(
            sharepoint_item_id=item.id,
            sharepoint_drive_id=drive_id,
            name=item.name,
            path=item.path,
            mime_type=mime_type,
            file_size=len(content),
            web_url=item.web_url,
            created_by=item.created_by,
            last_modified_by=item.last_modified_by,
            sharepoint_created_at=item.created_at,
            sharepoint_modified_at=item.modified_at,
            quickxor_hash=item.quickxor_hash,
            file_blob_id=blob.id,
            parent_item_id=item.parent_id,
        )

        # Log event
        SyncEvent.create(
            sync_run_id=sync_run.id,
            event_type="add",
            sharepoint_item_id=item.id,
            name=item.name,
            path=item.path,
            document_id=doc.id,
            file_size=len(content),
            file_blob_id=blob.id,
        )

        self._sync_metadata(doc.id, drive_id, item.id)
        stats.added += 1

    def _update_document(
        self,
        existing: Document,
        item: DriveItem,
        sync_run: SyncRun,
        stats: SyncStats,
    ) -> None:
        """Update an existing document."""
        if self.metadata_only:
            existing.update(
                name=item.name,
                path=item.path,
                mime_type=item.mime_type,
                file_size=item.size,
                web_url=item.web_url,
                last_modified_by=item.last_modified_by,
                sharepoint_modified_at=item.modified_at,
                quickxor_hash=item.quickxor_hash,
            )
            self._sync_metadata(existing.id, existing.sharepoint_drive_id, item.id)
            stats.modified += 1
            return

        # Download new content
        if item.download_url:
            content = self.sharepoint.download_file_by_url(item.download_url)
        else:
            content = self.sharepoint.download_file(existing.sharepoint_drive_id, item.id)

        stats.bytes_downloaded += len(content)

        # Verify quickXorHash if enabled
        if self.verify_quickxor and item.quickxor_hash:
            computed = quickxorhash(content)
            if computed != item.quickxor_hash:
                logger.warning(
                    "QuickXorHash mismatch for %s: expected %s, got %s",
                    item.path,
                    item.quickxor_hash,
                    computed,
                )

        # Calculate hash to check if content actually changed
        new_hash = self.storage.calculate_hash(content)
        old_blob = existing.get_blob()

        if old_blob and old_blob.sha256_hash == new_hash:
            # Content unchanged, just update metadata
            existing.update(
                name=item.name,
                path=item.path,
                web_url=item.web_url,
                last_modified_by=item.last_modified_by,
                sharepoint_modified_at=item.modified_at,
                quickxor_hash=item.quickxor_hash,
            )
            self._sync_metadata(existing.id, existing.sharepoint_drive_id, item.id)
            stats.unchanged += 1
            stats.modified -= 1  # Adjust since we thought it was modified
            return

        # Log the removal of old version
        SyncEvent.create(
            sync_run_id=sync_run.id,
            event_type="modify_remove",
            sharepoint_item_id=item.id,
            name=existing.name,
            path=existing.path,
            document_id=existing.id,
            file_size=existing.file_size,
            file_blob_id=existing.file_blob_id,
        )

        # Detect MIME type
        mime_type = item.mime_type or magic.from_buffer(content, mime=True)

        # Store new blob (old blob kept for reference tracking)
        new_blob = self.storage.store_content(content, mime_type)

        # Update document
        existing.update(
            name=item.name,
            path=item.path,
            mime_type=mime_type,
            file_size=len(content),
            web_url=item.web_url,
            last_modified_by=item.last_modified_by,
            sharepoint_modified_at=item.modified_at,
            quickxor_hash=item.quickxor_hash,
            file_blob_id=new_blob.id,
        )

        # Log the addition of new version
        SyncEvent.create(
            sync_run_id=sync_run.id,
            event_type="modify_add",
            sharepoint_item_id=item.id,
            name=item.name,
            path=item.path,
            document_id=existing.id,
            file_size=len(content),
            file_blob_id=new_blob.id,
        )

        self._sync_metadata(existing.id, existing.sharepoint_drive_id, item.id)
        stats.modified += 1

    def _restore_document(
        self,
        existing: Document,
        item: DriveItem,
        sync_run: SyncRun,
        stats: SyncStats,
    ) -> None:
        """Revive a soft-deleted document that reappeared in SharePoint.

        The blob may have been purged after the retention window, so content is
        re-downloaded whenever the document no longer references one. The
        deleted flag is cleared as part of the final update, so a failed
        download leaves the document deleted rather than active but contentless.
        """
        if self.metadata_only:
            existing.update(
                name=item.name,
                path=item.path,
                mime_type=item.mime_type,
                file_size=item.size,
                web_url=item.web_url,
                last_modified_by=item.last_modified_by,
                sharepoint_modified_at=item.modified_at,
                quickxor_hash=item.quickxor_hash,
                is_deleted=False,
            )
            SyncEvent.create(
                sync_run_id=sync_run.id,
                event_type="add",
                sharepoint_item_id=item.id,
                name=item.name,
                path=item.path,
                document_id=existing.id,
                file_size=item.size,
                file_blob_id=None,
            )
            self._sync_metadata(existing.id, existing.sharepoint_drive_id, item.id)
            stats.added += 1
            return

        if item.download_url:
            content = self.sharepoint.download_file_by_url(item.download_url)
        else:
            content = self.sharepoint.download_file(existing.sharepoint_drive_id, item.id)

        stats.bytes_downloaded += len(content)

        mime_type = item.mime_type or magic.from_buffer(content, mime=True)

        if self.verify_quickxor and item.quickxor_hash:
            computed = quickxorhash(content)
            if computed != item.quickxor_hash:
                logger.warning(
                    "QuickXorHash mismatch for %s: expected %s, got %s",
                    item.path,
                    item.quickxor_hash,
                    computed,
                )

        # Reuse the blob when the document still references identical content:
        # storing it again would raise its reference count without the document
        # holding a second reference, leaving it unpurgeable.
        old_blob = existing.get_blob()
        if old_blob is not None and old_blob.sha256_hash == self.storage.calculate_hash(content):
            blob = old_blob
        else:
            blob = self.storage.store_content(content, mime_type)

        existing.update(
            name=item.name,
            path=item.path,
            mime_type=mime_type,
            file_size=len(content),
            web_url=item.web_url,
            last_modified_by=item.last_modified_by,
            sharepoint_modified_at=item.modified_at,
            quickxor_hash=item.quickxor_hash,
            file_blob_id=blob.id,
            is_deleted=False,
        )

        SyncEvent.create(
            sync_run_id=sync_run.id,
            event_type="add",
            sharepoint_item_id=item.id,
            name=item.name,
            path=item.path,
            document_id=existing.id,
            file_size=len(content),
            file_blob_id=blob.id,
        )

        self._sync_metadata(existing.id, existing.sharepoint_drive_id, item.id)
        stats.added += 1

    def refresh_documents(self, docs: list[Document], sync_run: SyncRun) -> tuple[int, int, int]:
        """Refresh the SharePoint fields of this source's ``docs``; returns (modified,
        removed, errors).

        This pass doubles as the authoritative deletion check: it already calls Graph once
        per live document, so a 404 means the item no longer exists and the document is
        soft-deleted. It is the backstop for deletions the delta feed missed (expired token,
        downtime). Documents in a drive that is itself unreachable are skipped rather than
        deleted.
        """
        errors = 0
        removed = 0
        modified = 0
        drive_ok: dict[str, bool] = {}

        for doc in docs:
            drive_id = doc.sharepoint_drive_id
            if drive_id not in drive_ok:
                drive_ok[drive_id] = self.sharepoint.drive_exists(drive_id)
                if not drive_ok[drive_id]:
                    logger.error(
                        "Drive %s is unreachable; skipping its documents instead of "
                        "treating them as deleted",
                        drive_id,
                    )
            if not drive_ok[drive_id]:
                errors += 1
                sync_run.increment_counts(skipped=1)
                continue

            try:
                self._sync_metadata(doc.id, drive_id, doc.sharepoint_item_id, raise_missing=True)
                modified += 1
                sync_run.increment_counts(modified=1)
            except ItemNotFound:
                logger.info("Removing (no longer in SharePoint): %s", doc.path)
                self._remove_document(doc, sync_run)
                removed += 1
                sync_run.increment_counts(removed=1)
            except Exception as e:
                errors += 1
                sync_run.increment_counts(skipped=1)
                logger.warning("Metadata refresh failed for %s: %s", doc.name, e)

        if removed:
            logger.info("Metadata refresh soft-deleted %d missing document(s)", removed)
        return modified, removed, errors


def remove_disabled_source(source: Source, sync_run: SyncRun) -> int:
    """Soft-delete a disabled source's live documents (their blobs go after the purge window);
    returns how many. Its delta tokens go too, so enabling it again reads everything afresh
    and restores what is still there."""
    drives = set(source.drive_ids())
    removed = 0
    for doc in Document.get_all(include_deleted=False):
        if doc.sharepoint_drive_id not in drives:
            continue
        logger.info("Removing (source %s disabled): %s", source.key, doc.path)
        doc.soft_delete()
        SyncEvent.create(
            sync_run_id=sync_run.id,
            event_type="remove",
            sharepoint_item_id=doc.sharepoint_item_id,
            name=doc.name,
            path=doc.path,
            document_id=doc.id,
            file_size=doc.file_size,
            file_blob_id=doc.file_blob_id,
        )
        removed += 1
    for drive_id in drives:
        DeltaToken.delete_by_drive_id(drive_id)
    return removed


def connector_for(source: Source, storage: StorageService):
    """The sync for a source of its kind."""
    if source.kind == KIND_SHAREPOINT:
        return SyncService(source, storage_service=storage)
    if source.kind == KIND_FOLDER:
        from sharepoint_mirror.services.folder_sync import FolderSync

        return FolderSync(source, storage)
    raise ValueError(f"No connector for {source.kind} sources")


class SyncRunner:
    """One sync over the enabled sources (or one of them), each in isolation."""

    def __init__(self, connector=None, storage_service: StorageService | None = None):
        """``connector(source, storage)`` builds a source's sync (tests pass fakes)."""
        self.storage = storage_service or StorageService()
        self.connector = connector or connector_for

    def run_sync(
        self,
        full_sync: bool = False,
        dry_run: bool = False,
        source_key: str | None = None,
        library_name: str | None = None,
    ) -> SyncRun:
        """Sync every enabled source, or only ``source_key``.

        A source that fails is recorded on the source and named in the run's error; the
        run fails only when every source did. A disabled source's documents are removed.
        """
        if SyncRun.is_sync_in_progress():
            raise RuntimeError("A sync is already in progress")

        if source_key is not None:
            only = Source.get_by_key(source_key)
            if only is None:
                raise ValueError(f"No source {source_key}")
            sources = [only]
        else:
            sources = Source.get_all()

        sync_run = SyncRun.create(is_full_sync=full_sync)
        stats = SyncStats()
        failures: list[str] = []
        synced = 0
        try:
            for source in sources:
                if not source.enabled:
                    if not dry_run:
                        stats.removed += remove_disabled_source(source, sync_run)
                    continue
                try:
                    stats.add(
                        self.connector(source, self.storage).sync_source(
                            sync_run,
                            full_sync=full_sync,
                            dry_run=dry_run,
                            library_name=library_name,
                        )
                    )
                except Exception as e:
                    logger.exception("Sync of source %s failed", source.key)
                    failures.append(f"{source.name}: {e}")
                    if not dry_run:
                        source.record_sync(str(e))
                    continue
                synced += 1
                if not dry_run:
                    source.record_sync(None)

            if dry_run:
                return sync_run
            if failures and not synced:
                return sync_run.fail("; ".join(failures))
            sync_run = sync_run.complete(
                files_added=stats.added,
                files_modified=stats.modified,
                files_removed=stats.removed,
                files_unchanged=stats.unchanged,
                files_skipped=stats.skipped,
                bytes_downloaded=stats.bytes_downloaded,
                error_message="; ".join(failures) or None,
            )
            logger.info(
                f"Sync completed: added={stats.added}, modified={stats.modified}, "
                f"removed={stats.removed}, unchanged={stats.unchanged}, skipped={stats.skipped}"
            )
            return sync_run
        except Exception as e:
            logger.error(f"Sync failed: {e}")
            if not dry_run:
                sync_run.fail(str(e))
            raise

    def run_metadata_refresh(self) -> SyncRun:
        """Refresh the SharePoint fields of every live document of the enabled SharePoint
        sources (and remove those SharePoint no longer has)."""
        sync_run = SyncRun.create(sync_type="metadata")
        try:
            modified = removed = errors = total = 0
            for source in Source.get_all(enabled_only=True):
                if source.kind != KIND_SHAREPOINT:
                    continue
                drives = set(source.drive_ids())
                docs = [
                    d
                    for d in Document.get_all(include_deleted=False)
                    if d.sharepoint_drive_id in drives
                ]
                total += len(docs)
                sync_run.increment_counts(unchanged=len(docs))
                try:
                    m, r, e = self.connector(source, self.storage).refresh_documents(docs, sync_run)
                except Exception:
                    logger.exception("Metadata refresh of source %s failed", source.key)
                    errors += len(docs)
                    continue
                modified, removed, errors = modified + m, removed + r, errors + e
            # complete() overwrites the counters, so pass the tallies gathered here.
            sync_run = sync_run.complete(
                files_modified=modified,
                files_removed=removed,
                files_skipped=errors,
                files_unchanged=total,
            )
        except Exception as e:
            logger.exception("Metadata refresh failed")
            sync_run.fail(str(e))
        return sync_run

    def get_status(self) -> dict:
        """Get current sync status."""
        latest_run = SyncRun.get_latest()
        running = SyncRun.get_running()

        return {
            "is_running": running is not None,
            "current_run": running,
            "last_completed_run": latest_run
            if latest_run and latest_run.status != "running"
            else None,
            "total_documents": Document.count_all(),
            "total_size": Document.total_size(),
            "total_blobs": FileBlob.count_all(),
            "blobs_size": FileBlob.total_size(),
        }
