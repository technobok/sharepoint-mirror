"""Blob reclamation for documents deleted from SharePoint."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from flask import current_app

from sharepoint_mirror.models import Document
from sharepoint_mirror.services.storage import StorageService

logger = logging.getLogger(__name__)


@dataclass
class PurgeStats:
    """Result of a purge run."""

    documents: int = 0
    blobs_deleted: int = 0
    bytes_freed: int = 0


def purge_deleted(days: int | None = None, dry_run: bool = False) -> PurgeStats:
    """Release blobs held by documents soft-deleted longer than the retention window.

    The document row is kept as a tombstone; only its blob reference is
    dropped, and the blob file itself is removed once no other document shares
    that content. Documents without a recorded deleted_at are left alone.
    """
    if days is None:
        days = current_app.config.get("PURGE_DELETED_AFTER_DAYS", 30)
    assert days is not None

    stats = PurgeStats()
    if days < 0:
        logger.info("Purge disabled (PURGE_DELETED_AFTER_DAYS=%d)", days)
        return stats

    cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    docs = Document.get_purgeable(cutoff)
    if not docs:
        return stats

    storage = StorageService()
    for doc in docs:
        blob = doc.get_blob()
        stats.documents += 1
        if dry_run:
            logger.info("Would purge blob for %s (deleted %s)", doc.path, doc.deleted_at)
            continue

        if blob is not None:
            size = blob.file_size
            if storage.delete_blob(blob):
                stats.blobs_deleted += 1
                stats.bytes_freed += size
        doc.clear_blob()
        logger.info("Purged blob for %s (deleted %s)", doc.path, doc.deleted_at)

    return stats
