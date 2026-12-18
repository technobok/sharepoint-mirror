"""Admin blueprint: the landing page and the settings editor (ADMIN_GROUP only)."""

from flask import Blueprint, flash, g, redirect, render_template, request, url_for
from werkzeug.wrappers import Response

from sharepoint_mirror.blueprints.auth import admin_required
from sharepoint_mirror.services.app_settings import InvalidSetting, save_settings, stored_settings
from sharepoint_mirror.settings_meta import CATEGORY_LABELS, SETTING_DEFINITIONS

bp = Blueprint("admin", __name__, url_prefix="/admin")


def username() -> str:
    return str(getattr(g.get("user"), "username", "unknown"))


@bp.route("/")
@admin_required
def index() -> str:
    return render_template("admin/landing.html")


def by_category() -> dict[str, list[tuple[str, dict]]]:
    grouped: dict[str, list[tuple[str, dict]]] = {}
    for key, meta in SETTING_DEFINITIONS.items():
        grouped.setdefault(meta["category"], []).append((key, meta))
    return grouped


@bp.route("/settings")
@admin_required
def settings() -> str:
    stored = stored_settings()
    return render_template(
        "admin/settings.html",
        by_category=by_category(),
        category_labels=CATEGORY_LABELS,
        stored=stored,
        values={key: s.value for key, s in stored.items()},
    )


@bp.route("/settings", methods=["POST"])
@admin_required
def settings_save() -> str | Response:
    """Store the changed settings; nothing is stored if any value is invalid."""
    form = request.form.to_dict()
    try:
        changed = save_settings(form, username())
    except InvalidSetting as exc:
        flash(f"Nothing saved. {exc}", "error")
        stored = stored_settings()
        submitted = {key: s.value for key, s in stored.items()} | {
            k: v
            for k, v in form.items()
            if SETTING_DEFINITIONS.get(k, {}).get("value_type") != "secret"
        }
        for key, meta in SETTING_DEFINITIONS.items():
            if meta["value_type"] == "bool":
                submitted[key] = "true" if key in form else "false"
        return render_template(
            "admin/settings.html",
            by_category=by_category(),
            category_labels=CATEGORY_LABELS,
            stored=stored,
            values=submitted,
            invalid_key=exc.key,
        )
    if changed:
        flash(f"Saved {len(changed)} setting(s): {', '.join(changed)}.", "success")
    else:
        flash("No changes.", "info")
    return redirect(url_for("admin.settings"))
