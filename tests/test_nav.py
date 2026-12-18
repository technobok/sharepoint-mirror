"""The nav: the name links to gatekeeper's account page (where people log out)."""

import pytest

from sharepoint_mirror.blueprints.auth import derive_whoami_url


@pytest.mark.parametrize(
    ("login_url", "expected"),
    [
        (
            "https://reports.example.com/gatekeeper/auth/login",
            "https://reports.example.com/gatekeeper/auth/whoami",
        ),
        (None, "/gatekeeper/auth/whoami"),
        ("https://sso.example.com/start", "/gatekeeper/auth/whoami"),
    ],
)
def test_derive_whoami_url(login_url, expected):
    assert derive_whoami_url(login_url) == expected


def test_name_links_to_account_page_and_logout_is_gone(app, signed_in):
    signed_in["user"].groups = ["clara-support"]
    html = app.test_client().get("/").get_data(as_text=True)
    assert '<a href="/gatekeeper/auth/whoami" title="Your account">Pat Weaver</a>' in html
    assert "Logout" not in html
    assert 'class="nav-toggle"' in html
