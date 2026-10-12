"""ADMIN_GROUP gates the SQL page and starting syncs; other signed-in users browse."""

import pytest

from .conftest import FakeUser


@pytest.fixture
def client(app, signed_in):
    return app.test_client()


def test_a_non_admin_cannot_reach_sql_or_start_a_sync(client, signed_in):
    assert client.get("/sql/").status_code == 403
    assert client.post("/sql/", data={"sql": "DELETE FROM document"}).status_code == 403
    assert client.post("/sql/export", data={"sql": "SELECT 1"}).status_code == 403
    assert client.post("/sync/trigger").status_code == 403
    assert client.post("/sync/refresh-metadata").status_code == 403


def test_a_non_admin_still_browses_and_sees_no_admin_controls(client):
    assert client.get("/documents/").status_code == 200
    page = client.get("/sync/").get_data(as_text=True)
    assert "Sync Now" not in page and "Full Sync" not in page and "Refresh Metadata" not in page
    assert 'href="/sql/"' not in client.get("/").get_data(as_text=True)


def test_an_admin_reaches_sql_and_sees_the_controls(client, signed_in):
    signed_in["user"] = FakeUser("ada", ["clara-admin"])
    assert client.get("/sql/").status_code == 200
    assert "Sync Now" in client.get("/sync/").get_data(as_text=True)
    assert 'href="/sql/"' in client.get("/").get_data(as_text=True)


def test_the_admin_group_comes_from_config(app, client, signed_in):
    app.config["ADMIN_GROUP"] = "mirror-admins"
    signed_in["user"] = FakeUser("ada", ["clara-admin"])
    assert client.get("/sql/").status_code == 403
    signed_in["user"] = FakeUser("ada", ["mirror-admins"])
    assert client.get("/sql/").status_code == 200
