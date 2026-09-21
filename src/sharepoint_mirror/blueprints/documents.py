"""Document browsing blueprint."""

from io import BytesIO

from flask import Blueprint, abort, render_template, request, send_file
from werkzeug.wrappers import Response

from sharepoint_mirror.blueprints.auth import login_required
from sharepoint_mirror.models import Document, DocumentMetadata, Drive
from sharepoint_mirror.services import StorageService
from sharepoint_mirror.services.export import build_catalog_workbook

bp = Blueprint("documents", __name__, url_prefix="/documents")

CATALOG_METADATA_FIELDS = ["ExcludeFromChatDatabase", "Countryofrelevance"]


@bp.route("/")
@login_required
def index() -> str:
    """List all documents with search."""
    search = request.args.get("search", "").strip()
    page = request.args.get("page", 1, type=int)
    deleted = request.args.get("deleted", "") == "1"
    per_page = 50

    search_filter = search if search else None
    docs = Document.get_all(
        search=search_filter,
        limit=per_page,
        offset=(page - 1) * per_page,
        deleted_only=deleted,
    )

    total = Document.count_all(search=search_filter, deleted_only=deleted)
    deleted_total = Document.count_all(deleted_only=True)
    drives = {d.id: d for d in Drive.get_all()}

    context = {
        "documents": docs,
        "drives": drives,
        "search": search,
        "page": page,
        "per_page": per_page,
        "total": total,
        "deleted": deleted,
        "deleted_total": deleted_total,
    }

    # Check if HTMX request
    if request.headers.get("HX-Request"):
        return render_template("documents/_list.html", **context)

    return render_template("documents/index.html", **context)


@bp.route("/<int:doc_id>")
@login_required
def view(doc_id: int) -> str:
    """View document details."""
    doc = Document.get_by_id(doc_id)
    if doc is None:
        abort(404)
    assert doc is not None

    blob = doc.get_blob()
    drive = Drive.get_by_id(doc.sharepoint_drive_id)
    metadata = DocumentMetadata.get_for_document(doc.id)

    return render_template(
        "documents/view.html",
        document=doc,
        blob=blob,
        drive=drive,
        metadata=metadata,
    )


@bp.route("/<int:doc_id>/download")
@login_required
def download(doc_id: int) -> Response:
    """Download document file."""
    doc = Document.get_by_id(doc_id)
    if doc is None:
        abort(404)
    assert doc is not None

    blob = doc.get_blob()
    if blob is None:
        abort(404, "File content not available")
    assert blob is not None

    storage = StorageService()
    blob_path = storage.get_blob_path(blob)

    if not blob_path.exists():
        abort(404, "File not found in storage")

    return send_file(
        blob_path,
        mimetype=doc.mime_type or "application/octet-stream",
        as_attachment=True,
        download_name=doc.name,
    )


@bp.route("/<int:doc_id>/content")
@login_required
def content(doc_id: int) -> Response:
    """Serve document content (for inline viewing)."""
    doc = Document.get_by_id(doc_id)
    if doc is None:
        abort(404)
    assert doc is not None

    blob = doc.get_blob()
    if blob is None:
        abort(404, "File content not available")
    assert blob is not None

    storage = StorageService()
    blob_path = storage.get_blob_path(blob)

    if not blob_path.exists():
        abort(404, "File not found in storage")

    return send_file(
        blob_path,
        mimetype=doc.mime_type or "application/octet-stream",
    )


@bp.route("/catalog.xlsx")
@login_required
def catalog_xlsx() -> Response:
    """Export full document catalog as XLSX."""
    docs = Document.get_all(include_deleted=False)
    drives = {d.id: d for d in Drive.get_all()}
    metadata = DocumentMetadata.get_for_documents(CATALOG_METADATA_FIELDS)

    wb = build_catalog_workbook(docs, drives, CATALOG_METADATA_FIELDS, metadata)

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)

    return send_file(
        buf,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name="catalog.xlsx",
    )
