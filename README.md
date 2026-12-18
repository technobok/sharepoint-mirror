# SharePoint Mirror

Mirror SharePoint document libraries locally for browsing, search, and vector database ingestion. Uses Microsoft Graph API delta queries for efficient incremental sync and content-addressed blob storage for deduplication.

## Features

- **Incremental sync** via Graph API delta queries — only fetches changes since the last run
- **Content-addressed storage** — files are deduplicated by SHA256 hash
- **Full-text search** — SQLite FTS5 index on document names and paths
- **Web UI** — browse documents, view PDFs and text files, trigger syncs, review sync history
- **Flexible filtering** — include/exclude by extension, path prefix, or glob pattern
- **Metadata-only mode** — explore a SharePoint site structure without downloading content
- **QuickXorHash verification** — optional integrity check against SharePoint's server-side hashes
- **Custom metadata** — syncs SharePoint listItem.fields (e.g. Department, Country) into a queryable key-value store
- **Deletion tracking** — documents deleted in SharePoint are soft-deleted (delta feed, with the metadata refresh as backstop) and their content is purged after a retention window
- **CLI tools** — sync, export metadata, verify storage, inspect status

## Requirements

- Python 3.14+
- [uv](https://docs.astral.sh/uv/) package manager
- Azure AD app registration with SharePoint read permissions
- A [Gatekeeper](../gatekeeper/) instance (for web UI authentication)

## Docker Deployment

The `docker-compose.yml` runs two services — the web UI and a background sync worker — on a shared Docker network (`platform-net`) for use behind a reverse proxy.

```bash
docker compose build
docker compose up -d
```

The **worker** service runs periodic syncs (every `SYNC_INTERVAL` seconds, default 300). The web UI's "Sync Now" button coordinates with the worker — only one sync can run at a time. If either process is killed mid-sync, the stuck record is cleaned up on the next restart.

Data (SQLite database and blob storage) is persisted in the `instance/` directory. Configuration is mounted from `./config.ini`.

## Quick Start (without Docker)

```bash
# Install dependencies
make install

# Copy and edit configuration (instance/ is checked first, project root as fallback)
cp config.ini.example instance/config.ini
# Edit instance/config.ini with your Azure AD credentials and SharePoint site details

# Initialize the database
make init-db

# Test the SharePoint connection
.venv/bin/flask --app wsgi test-connection

# Run your first sync
make do-sync

# Start the web UI
make run
```

## Configuration

Copy `config.ini.example` to `instance/config.ini` (checked first) or `config.ini` in the project root (fallback) and fill in the sections:

### Sources and credentials

What the mirror copies is configured on **Admin > Sources** (admins only):

- **Sources** — a SharePoint site (optionally one library) with its own include paths, path patterns, extension filters and metadata-only mode; later also a folder. Each has a key, fixed once created, that names it in clara-ingest (each source's default repositories). One sync reads every enabled source: a source that fails is shown on the page with its error and named in the sync run, and the others go on. Disabling a source removes its documents at the next sync (their content goes after the purge window); enabling it again reads it afresh. A library can belong to one source only. **Sync now** syncs one source in the background.
- **Credentials** — Entra app registrations (tenant id, client id, client secret) with the `Sites.Read.All` application permission (or `Sites.Selected` granted per site). Several sources can share one, so a new secret is entered once. The secret is never shown; leaving it blank keeps it.

At the first start after migration 010, config.ini's `[sharepoint]` site and credentials and its `[sync]` filters become the credential "Hearing care" and the source `hearing-care`, which takes every existing library. After that those config.ini keys are not read: remove them.

```ini
# Seed values for the first source (read once)
[sharepoint]
TENANT_ID = your-tenant-id
CLIENT_ID = your-client-id
CLIENT_SECRET = your-client-secret
SITE_HOSTNAME = contoso.sharepoint.com
SITE_PATH = /sites/Documents
# LIBRARY_NAME = Documents  # optional, omit to sync all libraries
```

### Folder sources

A folder source mirrors the files of a directory under `SOURCES_ROOT` (`[sources] ROOT`; in Docker `/sources`, which the compose file mounts read-only from the host's `SOURCES_DIRECTORY`, default `./sources`). Every sync walks the whole folder: a file is read again only when its size or modified time changed, and stored again only when its content did; a file gone is removed, one back is restored (the same document, so its settings in clara-ingest stay); a rename is a removal and an addition. Hidden files (dot names) and symbolic links are skipped. The source's extension and pattern filters apply.

A missing folder, a folder with no files, or a manifest that cannot be read is an error for that source and changes nothing, so an unmounted share cannot empty the repository.

**Manifest.** An optional `manifest.json` at the folder's top level gives files their link on the site they came from; the link becomes the document's `web_url`, which Clara's citations open:

```json
{
  "files": {
    "Procedures/QP-01 Control of documents.pdf": {"url": "https://www.hiqms.com/..."}
  }
}
```

Keys are paths relative to the folder, `/`-separated and case-sensitive. Only `http://` and `https://` links are taken (others are ignored and logged). Files the manifest does not list have no link. Editing a link changes the document without reading the file again. The manifest itself is never a document.

CLI: `flask --app wsgi sync [--source KEY [--library NAME]]`; `test-connection`, `list-fields` and `refresh-metadata` take `--source KEY` when there is more than one SharePoint source.

### Gatekeeper Authentication

The web UI is protected by [Gatekeeper](../gatekeeper/) SSO. Add a `[gatekeeper]` section to `config.ini`:

```ini
[gatekeeper]
# Local mode — direct SQLite access (same host)
DB_PATH = /path/to/gatekeeper/instance/gatekeeper.sqlite3

# OR HTTP mode — remote API calls
# URL = https://auth.internal.example.com
# API_KEY = gk_...
```

Users log in via Gatekeeper's centralised login page (requires `server.login_url` to be set in Gatekeeper — see the [Gatekeeper README](../gatekeeper/README.md#centralised-sso-login)).

Only two Gatekeeper groups get in: the mirror holds every repository's documents, some of them limited to a group in Clara. `SUPPORT_GROUP` (`clara-support` by default) browses documents and sync history; `ADMIN_GROUP` (`clara-admin`) also gets the **Admin** area and the sync buttons:

```ini
[access]
ADMIN_GROUP = clara-admin
SUPPORT_GROUP = clara-support
```

### Admin

**Admin** (admins only) holds **Settings**, **Sources** and the **SQL Query** page. Settings covers the access groups, the sync schedule (`SYNC_INTERVAL`, `METADATA_REFRESH_INTERVAL`), the purge window (`PURGE_DELETED_AFTER_DAYS`) and download limits (`SYNC_DOWNLOAD_TIMEOUT`, `SYNC_MAX_FILE_SIZE_MB`, `SYNC_VERIFY_QUICKXOR_HASH`, `SYNC_EXCLUDE_METADATA_FIELDS`). A saved setting is stored in the `app_setting` table and overrides config.ini, which only seeds the starting values; the web app and the sync worker reload it without a restart. Paths, Gatekeeper, server and proxy options stay in config.ini.

### Folders and paths

Folders are stored by SharePoint item id, and each document records its containing folder. Paths are rebuilt from that parent chain on every sync, because Graph's delta feed does not resend a folder's files when the folder is renamed or moved. After upgrading to schema version 8, run one full sync (`flask --app wsgi sync --full`) to record the folders; files whose modified date has not changed are not downloaded again.

### Sync Filtering

Each source has its own filters (Admin > Sources): extensions to include or exclude, path prefixes (boundary-aware: `/Projects/Active` matches `/Projects/Active/file.pdf`, not `/Projects/ActiveOld/file.pdf`), and glob patterns (first match wins, `!` excludes, `**` recursive; with any include pattern, unmatched files are left out). Before migration 010 they were the `[sync]` keys `INCLUDE_EXTENSIONS`, `EXCLUDE_EXTENSIONS`, `INCLUDE_PATHS`, `PATH_PATTERNS` and `METADATA_ONLY`, which now only seed the first source. The size limit and the QuickXorHash check apply to every source (Admin > Settings).

## Make Targets

| Target | Description |
|---|---|
| `make install` | Install dependencies with uv |
| `make init-db` | Create the database |
| `make migrate-db` | Run pending database migrations |
| `make run` | Start the web server |
| `make rundev` | Start with debug mode |
| `make do-sync` | Run an incremental sync |
| `make do-sync-dry` | Preview sync changes without applying |
| `make do-sync-full` | Full sync (ignore delta tokens) |
| `make status` | Show sync status and statistics |
| `make list` | List synced documents |
| `make list-fields` | List SharePoint library column definitions |
| `make refresh-metadata` | Re-fetch custom metadata for all synced documents |
| `make purge-deleted` | Release blobs of documents deleted past the retention window |
| `make check` | Run ruff format/lint + ty typecheck |
| `make clean` | Remove temp files and database |

## CLI Commands

All commands are available through Flask's CLI:

```bash
# Sync
flask --app wsgi sync [--full] [--dry-run] [-l LIBRARY] [-v]

# Status and listing
flask --app wsgi status
flask --app wsgi list [--search TEXT] [--limit N] [--deleted] [--json]

# Export metadata (for vector DB ingestion)
flask --app wsgi export-metadata [-o FILE] [-f json|jsonl] [--include-blob-path]

# Custom metadata
flask --app wsgi list-fields [--library NAME] [--include-hidden]
flask --app wsgi refresh-metadata [-l LIBRARY] [-v]

# Deleted documents
flask --app wsgi purge-deleted [--days N] [--dry-run]

# Maintenance
flask --app wsgi test-connection
flask --app wsgi clear-delta-tokens
flask --app wsgi verify-storage
```

## Deleted Documents

A document deleted in SharePoint is soft-deleted here: the row is kept (with `deleted_at` set) and a `remove` sync event is logged, while the blob is retained for the retention window.

Two detection paths:

1. **Delta sync** — Graph reports the deletion with a `deleted` facet and no name; the document is matched by SharePoint item id.
2. **Metadata refresh** — a `404` for an item that is still marked live means it is gone. This is the backstop for deletions the delta feed missed (expired token, downtime). If the library itself is unreachable, its documents are skipped rather than deleted.

Deleted documents drop out of the document list (use the *Show deleted* filter), the XLSX catalog and the metadata export, which is how downstream consumers such as clara-ingest learn to remove them.

Blobs are released by `purge-deleted` once `PURGE_DELETED_AFTER_DAYS` (default 30) has passed; the worker runs this daily. The document row survives as a tombstone, and a document restored from the recycle bin is revived in place — re-downloading its content if the blob was already purged.

## Architecture

```
worker/
└── sync_worker.py           # Background sync worker (periodic)

src/sharepoint_mirror/
├── __init__.py              # Flask app factory
├── cli.py                   # CLI commands
├── db.py                    # Database layer (APSW, WAL mode)
├── quickxorhash.py          # QuickXorHash implementation
├── models/                  # Data models
│   ├── document.py          #   SharePoint document metadata
│   ├── file_blob.py         #   Content-addressed blob storage
│   ├── sync_run.py          #   Sync operation records
│   ├── sync_event.py        #   Individual change events
│   ├── document_metadata.py  #   Custom metadata key-value store
│   └── delta_token.py       #   Graph API delta links
├── services/
│   ├── sharepoint.py        # Microsoft Graph API client
│   ├── storage.py           # Blob storage (SHA256 dedup)
│   └── sync.py              # Sync orchestration
├── blueprints/
│   ├── documents.py         # /documents — browse, search, download
│   ├── sync.py              # /sync — history, trigger syncs
│   └── viewer.py            # /viewer — PDF and text viewers
├── templates/               # Jinja2 + HTMX
└── static/                  # CSS (PicoCSS), JS
```

**Storage layout:** Blobs are stored in `instance/blobs/` using a `{hash[:2]}/{hash[2:4]}/{hash}` directory structure. Identical files across SharePoint are stored once.

**Database:** SQLite via APSW with WAL mode, FTS5 full-text search, foreign keys, and schema migrations.

**Frontend:** Server-rendered templates with HTMX for dynamic updates. No SPA — the web UI works without JavaScript for basic browsing.

## License

[MIT](LICENSE)
