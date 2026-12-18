"""Admin > Settings: stored settings override config.ini and reach every process."""

import pytest
from flask import Flask

from sharepoint_mirror import create_app
from sharepoint_mirror.services import app_settings

from .conftest import FakeUser


@pytest.fixture
def client(app, signed_in):
    signed_in["user"] = FakeUser("ada", ["clara-admin"])
    return app.test_client()


def form_from(app: Flask, **changes: str) -> dict[str, str]:
    """The settings form as the page submits it: every value, ticked checkboxes only."""
    with app.app_context():
        stored = app_settings.stored_settings()
    form = {}
    for key, meta in app_settings.SETTING_DEFINITIONS.items():
        value = stored[key].value
        if meta["value_type"] == "bool":
            if value == "true":
                form[key] = "true"
        else:
            form[key] = value
    form.update(changes)
    return form


def test_settings_are_seeded_from_config_and_then_win_over_it(tmp_path) -> None:
    config = {
        "TESTING": True,
        "DATABASE_PATH": str(tmp_path / "m.sqlite3"),
        "BLOBS_DIRECTORY": str(tmp_path / "blobs"),
        "SYNC_INTERVAL": 600,
    }
    app = create_app(config)
    with app.app_context():
        assert app_settings.stored_settings()["SYNC_INTERVAL"].value == "600"
        assert app_settings.stored_settings()["SYNC_INTERVAL"].updated_by == "config.ini"
    # A later config value does not replace the stored one.
    again = create_app(config | {"SYNC_INTERVAL": 900})
    assert again.config["SYNC_INTERVAL"] == 600


def test_a_save_applies_here_and_in_other_processes_without_a_restart(app, client, tmp_path):
    other = create_app(
        {
            "TESTING": True,
            "DATABASE_PATH": app.config["DATABASE_PATH"],
            "BLOBS_DIRECTORY": str(tmp_path / "blobs"),
        }
    )
    resp = client.post("/admin/settings", data=form_from(app, SYNC_INTERVAL="1200"))
    assert resp.status_code == 302
    assert app.config["SYNC_INTERVAL"] == 1200
    assert other.config["SYNC_INTERVAL"] == 300
    with other.app_context():
        assert app_settings.refresh_if_changed(other)
    assert other.config["SYNC_INTERVAL"] == 1200
    with app.app_context():
        assert app_settings.stored_settings()["SYNC_INTERVAL"].updated_by == "ada"


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("SYNC_INTERVAL", "often", "whole number"),
        ("SYNC_INTERVAL", "5", "at least 60"),
        ("PURGE_DELETED_AFTER_DAYS", "-2", "at least -1"),
        ("SUPPORT_GROUP", " ", "cannot be empty"),
    ],
)
def test_an_invalid_value_saves_nothing(app, client, key, value, message) -> None:
    form = form_from(app, **{key: value, "SYNC_MAX_FILE_SIZE_MB": "7"})
    page = client.post("/admin/settings", data=form).get_data(as_text=True)
    assert "Nothing saved" in page and message in page
    assert 'aria-invalid="true"' in page
    with app.app_context():
        assert app_settings.stored_settings()["SYNC_MAX_FILE_SIZE_MB"].value == "100"


def test_an_unticked_checkbox_is_false(app, client) -> None:
    client.post("/admin/settings", data=form_from(app, SYNC_VERIFY_QUICKXOR_HASH="true"))
    assert app.config["SYNC_VERIFY_QUICKXOR_HASH"] is True
    form = form_from(app)
    form.pop("SYNC_VERIFY_QUICKXOR_HASH")
    client.post("/admin/settings", data=form)
    assert app.config["SYNC_VERIFY_QUICKXOR_HASH"] is False


def test_the_settings_page_lists_every_setting(app, client) -> None:
    page = client.get("/admin/settings").get_data(as_text=True)
    for key in app_settings.SETTING_DEFINITIONS:
        assert key in page


def test_migration_009_gives_the_settings_table_its_new_shape(app, tmp_path) -> None:
    import shutil
    from pathlib import Path

    from sharepoint_mirror.db import get_db, get_schema_version, migrate_db

    only_009 = tmp_path / "migrations"
    only_009.mkdir()
    shutil.copy(Path(__file__).parent.parent / "database" / "migrations" / "009_app_setting.sql", only_009)

    with app.app_context():
        db = get_db()
        db.execute(
            "DROP TABLE app_setting;"
            "CREATE TABLE app_setting (key TEXT PRIMARY KEY, value TEXT NOT NULL, description TEXT);"
            "INSERT INTO app_setting VALUES ('sync_in_progress', '0', 'Flag');"
            "UPDATE db_metadata SET value = '8' WHERE key = 'schema_version';"
        )
        migrate_db(only_009)
        assert get_schema_version() == 9
        columns = [r[1] for r in db.execute("PRAGMA table_info(app_setting)")]
        assert columns == ["key", "value", "updated_at", "updated_by"]
        assert app_settings.stored_settings() == {}
