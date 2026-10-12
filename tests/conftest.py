"""Shared fixtures: an app on a temporary database and a fake Graph client."""

from dataclasses import replace

import pytest
from flask import Flask, g

from sharepoint_mirror import create_app
from sharepoint_mirror.services.sharepoint import Drive, DriveItem

DRIVE = Drive(id="drive-1", name="Documents", web_url=None)


def item(item_id: str, name: str, parent: str | None, **kwargs) -> DriveItem:
    """A drive item as the delta feed returns it; files unless folder=True."""
    folder = kwargs.pop("folder", False)
    base = DriveItem(
        id=item_id,
        name=name,
        path=kwargs.pop("path", f"/{name}"),
        is_folder=folder,
        size=None if folder else 4,
        mime_type=None if folder else "application/pdf",
        web_url=None,
        created_by=None,
        last_modified_by=None,
        created_at="2026-01-01T00:00:00Z",
        modified_at="2026-01-01T00:00:00Z",
        download_url=None if folder else f"https://download/{item_id}",
        parent_id=parent,
    )
    return replace(base, **kwargs)


def deleted(item_id: str) -> DriveItem:
    """A deletion: Graph sends only the id (no name, no folder facet)."""
    return item(item_id, "", None, is_deleted=True, path="/")


class FakeSharePoint:
    """Serves one prepared delta page per sync call."""

    def __init__(self) -> None:
        self.pages: list[list[DriveItem]] = []

    def get_drives(self) -> list[Drive]:
        return [DRIVE]

    def get_drive_items_delta(self, drive_id, delta_link=None):
        return self.pages.pop(0), "delta-link"

    def download_file_by_url(self, url: str) -> bytes:
        return url.encode()

    def get_item_fields(self, drive_id, item_id):
        return {}


class FakeGatekeeper:
    """Configured but serving no login page, so the account link falls back."""

    def get_login_url(self) -> None:
        return None


class FakeUser:
    def __init__(self, username: str, groups: list[str], fullname: str = "") -> None:
        self.username = username
        self.groups = groups
        self.fullname = fullname

    def in_group(self, name: str) -> bool:
        return name in self.groups


@pytest.fixture
def app(tmp_path) -> Flask:
    return create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "test",
            "DATABASE_PATH": str(tmp_path / "mirror.sqlite3"),
            "BLOBS_DIRECTORY": str(tmp_path / "blobs"),
        }
    )


@pytest.fixture
def signed_in(app):
    """Sign requests in as a user with the groups set on the returned holder."""
    holder = {"user": FakeUser("pat", [], "Pat Weaver")}
    app.config["GATEKEEPER_CLIENT"] = FakeGatekeeper()

    @app.before_request
    def sign_in() -> None:
        g.user = holder["user"]

    return holder
