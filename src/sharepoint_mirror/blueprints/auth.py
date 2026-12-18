"""Authentication blueprint using Gatekeeper SSO."""

import functools
from collections.abc import Callable
from typing import Any

from flask import (
    Blueprint,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)
from werkzeug.wrappers import Response

bp = Blueprint("auth", __name__, url_prefix="/auth")


@bp.before_app_request
def load_logged_in_user() -> None:
    """Load user from Gatekeeper cookie before each request.

    If Gatekeeper is not configured, g.user remains None and the
    login_required decorator is a no-op (open access).
    """
    if not hasattr(g, "user"):
        g.user = None


def _is_htmx() -> bool:
    return request.headers.get("HX-Request") == "true"


def login_required(view: Callable[..., Any]) -> Callable[..., Any]:
    """Decorator for every page: anonymous users go to the login page (401 for HTMX
    requests), and only ADMIN_GROUP and SUPPORT_GROUP get in.

    When Gatekeeper is not configured, all requests pass through (open access).
    """

    @functools.wraps(view)
    def wrapped_view(*args: Any, **kwargs: Any) -> Any:
        # If gatekeeper is not configured, allow all requests
        if not current_app.config.get("GATEKEEPER_CLIENT"):
            return view(*args, **kwargs)
        if g.get("user") is None:
            if _is_htmx():
                return "", 401
            return redirect(url_for("auth.login", next=request.url))
        if not is_support():
            return BACK_OFFICE_ONLY
        return view(*args, **kwargs)

    return wrapped_view


BACK_OFFICE_ONLY = (
    "SharePoint Mirror is open to the Clara admin and support groups only.",
    403,
)


def is_support() -> bool:
    """Whether the current user may use the app at all: ADMIN_GROUP or SUPPORT_GROUP. The
    mirror holds every repository's documents, some limited to a group in Clara."""
    if not current_app.config.get("GATEKEEPER_CLIENT"):
        return True
    user = g.get("user")
    return user is not None and (
        user.in_group(current_app.config["ADMIN_GROUP"])
        or user.in_group(current_app.config["SUPPORT_GROUP"])
    )


def is_admin() -> bool:
    """Whether the current user may change settings, run SQL and start syncs (ADMIN_GROUP).

    Without Gatekeeper the app is open to everyone, as login_required is.
    """
    if not current_app.config.get("GATEKEEPER_CLIENT"):
        return True
    user = g.get("user")
    return user is not None and user.in_group(current_app.config["ADMIN_GROUP"])


def admin_required(view: Callable[..., Any]) -> Callable[..., Any]:
    """Decorator for admin-only views: login first, then 403 for non-admins."""

    @functools.wraps(view)
    @login_required
    def wrapped_view(*args: Any, **kwargs: Any) -> Any:
        if not is_admin():
            return "Forbidden: this page is for administrators.", 403
        return view(*args, **kwargs)

    return wrapped_view


def derive_whoami_url(login_url: str | None) -> str:
    """Gatekeeper's account page, where people see who they are signed in as and log out.

    It sits beside gatekeeper's login page, so it is derived from the login URL
    gatekeeper reports, falling back to where Caddy serves it.
    """
    if login_url and login_url.endswith("/auth/login"):
        return login_url.removesuffix("/login") + "/whoami"
    return "/gatekeeper/auth/whoami"


def whoami_url() -> str:
    gk = current_app.config.get("GATEKEEPER_CLIENT")
    return derive_whoami_url(gk.get_login_url() if gk else None)


@bp.app_context_processor
def inject_roles() -> dict[str, Any]:
    """Expose is_admin to every template, to hide what non-admins cannot use, and the
    account page link (the function: only the nav of a signed-in page calls it)."""
    return {"is_admin": is_admin(), "whoami_url": whoami_url}


@bp.route("/login")
def login() -> str | Response:
    """Redirect to Gatekeeper SSO login, or show fallback page."""
    if g.get("user"):
        return redirect(url_for("index"))

    gk = current_app.config.get("GATEKEEPER_CLIENT")
    if not gk:
        return render_template("auth/login.html", login_url=None)

    login_url = gk.get_login_url()
    if not login_url:
        return render_template("auth/login.html", login_url=None)

    next_url = request.args.get("next", url_for("index"))
    callback_url = url_for("auth.verify", _external=True)

    return redirect(
        f"{login_url}?app_name=SharePoint+Mirror&callback_url={callback_url}&next={next_url}"
    )


@bp.route("/verify")
def verify() -> Response:
    """Verify magic link token from Gatekeeper."""
    gk = current_app.config.get("GATEKEEPER_CLIENT")
    if not gk:
        flash("Authentication is not configured.", "error")
        return redirect(url_for("index"))

    token = request.args.get("token", "")
    result = gk.verify_magic_link(token)

    if not result:
        flash("Invalid or expired login link. Please request a new one.", "error")
        return redirect(url_for("auth.login"))

    user, redirect_url = result

    response = redirect(redirect_url or url_for("index"))
    gk.set_session_cookie(response, user)

    flash(f"Welcome, {user.username}!", "success")
    return response


@bp.route("/logout")
def logout() -> Response:
    """Log out the current user."""
    response = redirect(url_for("auth.login"))
    response.delete_cookie("gk_session")
    flash("You have been logged out.", "info")
    return response
