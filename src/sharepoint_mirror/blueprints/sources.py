"""Admin > Sources: what the mirror copies documents from, and the credentials it signs in with.

ADMIN_GROUP only. A source's key is fixed once created (clara-ingest files each source's
default repositories under it). A credential's secret is never shown: leaving it blank keeps
the stored one. Disabling a source removes its documents at the next sync.
"""

import logging
import threading

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)
from werkzeug.exceptions import NotFound
from werkzeug.wrappers import Response

from sharepoint_mirror.blueprints.auth import admin_required
from sharepoint_mirror.db import get_db
from sharepoint_mirror.models import Credential, Source, SyncRun
from sharepoint_mirror.models.source import KIND_FOLDER, KIND_SHAREPOINT
from sharepoint_mirror.services import sources as svc

logger = logging.getLogger(__name__)

bp = Blueprint("sources", __name__, url_prefix="/admin/sources")

KIND_LABELS = {KIND_SHAREPOINT: "SharePoint site", KIND_FOLDER: "Folder"}


def username() -> str:
    return str(getattr(g.get("user"), "username", "unknown"))


def document_counts() -> dict[int, int]:
    """Live documents per source id."""
    rows = get_db().execute(
        "SELECT dr.source_id, COUNT(*) FROM document d JOIN drive dr "
        "ON dr.id = d.sharepoint_drive_id WHERE d.is_deleted = 0 GROUP BY dr.source_id"
    )
    return {int(sid): int(n) for sid, n in rows if sid is not None}


@bp.route("/")
@admin_required
def index() -> str:
    credentials = Credential.get_all()
    return render_template(
        "admin/sources.html",
        sources=Source.get_all(),
        credentials=credentials,
        credential_names={c.id: c.name for c in credentials},
        counts=document_counts(),
        describe=svc.describe,
        kind_labels=KIND_LABELS,
        kinds=enabled_kinds(),
    )


def enabled_kinds() -> list[str]:
    """The kinds a new source can have."""
    return [KIND_SHAREPOINT, KIND_FOLDER]


# --- sources ---------------------------------------------------------------------------------


@bp.route("/new/<kind>", methods=["GET", "POST"])
@admin_required
def create(kind: str) -> str | Response:
    if kind not in enabled_kinds():
        abort(404)
    form = request.form.to_dict() if request.method == "POST" else {"enabled": "1"}
    if request.method == "POST":
        try:
            source = svc.create_source(kind, form.get("key", ""), form, username())
        except svc.SourceError as exc:
            flash(f"Not added. {exc}", "error")
        else:
            flash(
                f"Added {source.name}. It is synced with the others from the next sync; give it "
                "default repositories in Clara Ingest (Admin > Repositories), or its documents "
                "stay out of chat.",
                "success",
            )
            return redirect(url_for("sources.index"))
    return render_template(
        "admin/source_edit.html",
        source=None,
        kind=kind,
        kind_label=KIND_LABELS[kind],
        form=form,
        credentials=Credential.get_all(),
        sources_root=svc.sources_root(),
    )


def source_or_404(key: str) -> Source:
    source = Source.get_by_key(key)
    if source is None:
        raise NotFound()
    return source


def form_of(source: Source) -> dict[str, str]:
    """A source's stored values as the edit form shows them."""
    form = {k: v for k, v in source.settings.items() if isinstance(v, str)}
    form["name"] = source.name
    form["enabled"] = "1" if source.enabled else ""
    form["metadata_only"] = "1" if source.flag("metadata_only") else ""
    form["credential_id"] = str(source.credential_id or "")
    return form


@bp.route("/<key>/edit", methods=["GET", "POST"])
@admin_required
def edit(key: str) -> str | Response:
    source = source_or_404(key)
    form = request.form.to_dict() if request.method == "POST" else form_of(source)
    if request.method == "POST":
        try:
            updated = svc.update_source(source, form, username())
        except svc.SourceError as exc:
            flash(f"Not saved. {exc}", "error")
        else:
            note = ""
            if source.enabled and not updated.enabled:
                note = " Its documents are removed at the next sync."
            flash(f"Saved {updated.name}.{note}", "success")
            return redirect(url_for("sources.index"))
    return render_template(
        "admin/source_edit.html",
        source=source,
        kind=source.kind,
        kind_label=KIND_LABELS.get(source.kind, source.kind),
        form=form,
        credentials=Credential.get_all(),
        sources_root=svc.sources_root(),
    )


@bp.route("/<key>/delete", methods=["POST"])
@admin_required
def delete(key: str) -> Response:
    source = source_or_404(key)
    try:
        svc.delete_source(source)
    except svc.SourceError as exc:
        flash(f"Not deleted. {exc}", "error")
    else:
        flash(f"Deleted {source.name}.", "success")
    return redirect(url_for("sources.index"))


@bp.route("/<key>/sync", methods=["POST"])
@admin_required
def sync_now(key: str) -> Response:
    """Sync one source now, in the background; its result shows on this page."""
    source = source_or_404(key)
    if not source.enabled:
        flash(f"{source.name} is disabled.", "warning")
        return redirect(url_for("sources.index"))
    if SyncRun.is_sync_in_progress():
        flash("A sync is already in progress.", "warning")
        return redirect(url_for("sources.index"))

    app = current_app._get_current_object()  # ty: ignore[unresolved-attribute]

    def run() -> None:
        from sharepoint_mirror.services.sync import SyncRunner

        with app.app_context():
            try:
                SyncRunner().run_sync(source_key=key)
            except Exception:
                logger.exception("Sync of %s started from Admin > Sources failed", key)

    logger.info("Sync of source %s triggered via Admin > Sources", key)
    threading.Thread(target=run, daemon=True).start()
    flash(f"Syncing {source.name}: see Sync for progress.", "info")
    return redirect(url_for("sources.index"))


# --- credentials ---------------------------------------------------------------------------------


def credential_or_404(credential_id: int) -> Credential:
    credential = Credential.get_by_id(credential_id)
    if credential is None:
        raise NotFound()
    return credential


@bp.route("/credentials/new", methods=["GET", "POST"])
@bp.route("/credentials/<int:credential_id>", methods=["GET", "POST"])
@admin_required
def credential(credential_id: int | None = None) -> str | Response:
    existing = credential_or_404(credential_id) if credential_id is not None else None
    if request.method == "POST":
        form = request.form.to_dict()
        try:
            saved = svc.save_credential(existing, form, username())
        except svc.SourceError as exc:
            flash(f"Not saved. {exc}", "error")
            form.pop("client_secret", None)
        else:
            flash(f"Saved the credential {saved.name}.", "success")
            return redirect(url_for("sources.index"))
    else:
        form = (
            {
                "name": existing.name,
                "tenant_id": existing.tenant_id,
                "client_id": existing.client_id,
            }
            if existing
            else {}
        )
    return render_template("admin/credential_edit.html", credential=existing, form=form)


@bp.route("/credentials/<int:credential_id>/delete", methods=["POST"])
@admin_required
def credential_delete(credential_id: int) -> Response:
    existing = credential_or_404(credential_id)
    try:
        svc.delete_credential(existing)
    except svc.SourceError as exc:
        flash(f"Not deleted. {exc}", "error")
    else:
        flash(f"Deleted the credential {existing.name}.", "success")
    return redirect(url_for("sources.index"))
