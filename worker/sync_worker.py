"""Background sync worker — runs SharePoint sync on a periodic schedule."""

import logging
import signal
import time
from datetime import UTC, datetime

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("sharepoint_mirror.worker")

_running = True


def _handle_signal(signum: int, frame: object) -> None:
    global _running
    log.info("Received signal %s, shutting down...", signum)
    _running = False


signal.signal(signal.SIGINT, _handle_signal)
signal.signal(signal.SIGTERM, _handle_signal)


def _recover_stuck_runs() -> None:
    """Mark any running sync_run records as failed (from a previous crash)."""
    from sharepoint_mirror.db import get_db, transaction

    cursor = get_db().cursor()
    cursor.execute("SELECT COUNT(*) FROM sync_run WHERE status = 'running'")
    row = cursor.fetchone()
    stuck = int(row[0]) if row else 0
    if stuck:
        with transaction() as cur:
            cur.execute(
                "UPDATE sync_run SET status = 'failed', "
                "completed_at = ?, error_message = 'Interrupted (recovered on worker startup)' "
                "WHERE status = 'running'",
                (datetime.now(UTC).isoformat(),),
            )
        log.info("Recovered %d stuck sync run(s)", stuck)


def run() -> None:
    """Main worker loop."""
    from sharepoint_mirror import create_app

    app = create_app()

    interval: int = app.config["SYNC_INTERVAL"]

    # Clean up any sync runs left running by a previous crash/kill
    with app.app_context():
        _recover_stuck_runs()

    metadata_interval: int = app.config.get("METADATA_REFRESH_INTERVAL", 1800)
    last_metadata_refresh = 0.0
    purge_after_days: int = app.config.get("PURGE_DELETED_AFTER_DAYS", 30)
    purge_interval = 86400.0
    last_purge = 0.0

    log.info(
        "Sync worker started (interval=%ds, metadata_refresh_interval=%ds, "
        "purge_deleted_after_days=%d)",
        interval,
        metadata_interval,
        purge_after_days,
    )

    while _running:
        with app.app_context():
            try:
                from sharepoint_mirror.models import SyncRun
                from sharepoint_mirror.services.sync import SyncService

                if SyncRun.is_sync_in_progress():
                    log.info("Sync already in progress, skipping")
                else:
                    log.info("Starting sync")
                    service = SyncService()
                    run_result = service.run_sync()
                    log.info(
                        "Sync completed: added=%d, modified=%d, removed=%d",
                        run_result.files_added,
                        run_result.files_modified,
                        run_result.files_removed,
                    )

                    # Metadata refresh on configurable interval
                    if (
                        metadata_interval > 0
                        and (time.monotonic() - last_metadata_refresh) >= metadata_interval
                    ):
                        if not SyncRun.is_sync_in_progress():
                            log.info("Starting periodic metadata refresh")
                            meta_run = service.run_metadata_refresh()
                            log.info(
                                "Metadata refresh completed: %d modified, %d removed, %d errors",
                                meta_run.files_modified,
                                meta_run.files_removed,
                                meta_run.files_skipped,
                            )
                            last_metadata_refresh = time.monotonic()

                    # Reclaim blobs of long-deleted documents, once a day
                    if (
                        purge_after_days >= 0
                        and (time.monotonic() - last_purge) >= purge_interval
                    ):
                        from sharepoint_mirror.services.purge import purge_deleted

                        purge_stats = purge_deleted()
                        if purge_stats.documents:
                            log.info(
                                "Purged %d deleted document(s): %d blob(s), %.1f MB freed",
                                purge_stats.documents,
                                purge_stats.blobs_deleted,
                                purge_stats.bytes_freed / (1024 * 1024),
                            )
                        last_purge = time.monotonic()
            except Exception:
                log.exception("Error in sync worker loop")

        # Sleep in small increments so we can respond to signals
        for _ in range(interval * 10):
            if not _running:
                break
            time.sleep(0.1)

    log.info("Sync worker stopped.")


if __name__ == "__main__":
    run()
