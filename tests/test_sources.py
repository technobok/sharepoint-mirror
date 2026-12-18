"""Sources and credentials: seeding from config.ini, one sync over every source, the page."""

import shutil
from pathlib import Path

import pytest

from sharepoint_mirror import create_app
from sharepoint_mirror.db import get_db, get_schema_version, migrate_db
from sharepoint_mirror.models import Credential, DeltaToken, Document, Drive, Source, SyncRun
from sharepoint_mirror.models.source import KIND_SHAREPOINT
from sharepoint_mirror.services import sources as svc
from sharepoint_mirror.services.sharepoint import Drive as GraphDrive
from sharepoint_mirror.services.storage import StorageService
from sharepoint_mirror.services.sync import SyncRunner, SyncService

from .conftest import FakeSharePoint, FakeUser, item

MIGRATIONS = Path(__file__).parent.parent / "database" / "migrations"

SITE_CONFIG = {
    "SHAREPOINT_TENANT_ID": "tenant",
    "SHAREPOINT_CLIENT_ID": "client",
    "SHAREPOINT_CLIENT_SECRET": "s3cret",
    "SHAREPOINT_SITE_HOSTNAME": "demant.sharepoint.com",
    "SHAREPOINT_SITE_PATH": "/sites/WI",
    "SHAREPOINT_LIBRARY_NAME": "Documents",
    "SYNC_INCLUDE_PATHS": "/Clinical",
    "SYNC_EXCLUDE_EXTENSIONS": ".exe",
}


def new_app(tmp_path: Path, **config):
    return create_app(
        {
            "TESTING": True,
            "DATABASE_PATH": str(tmp_path / "m.sqlite3"),
            "BLOBS_DIRECTORY": str(tmp_path / "blobs"),
            "SOURCES_ROOT": str(tmp_path / "sources"),
        }
        | config
    )


# --- seeding --------------------------------------------------------------------------------------


def test_config_ini_s_site_becomes_the_first_source_once(tmp_path):
    app = new_app(tmp_path, **SITE_CONFIG)
    with app.app_context():
        source = Source.get_by_key("hearing-care")
        assert source is not None and source.kind == KIND_SHAREPOINT and source.enabled
        assert source.settings["site_hostname"] == "demant.sharepoint.com"
        assert source.settings["library"] == "Documents"
        assert source.settings["include_paths"] == "/Clinical"
        assert source.settings["exclude_extensions"] == ".exe"
        credential = Credential.get_by_id(source.credential_id or 0)
        assert credential is not None and credential.name == "Hearing care"
        assert (credential.tenant_id, credential.client_secret) == ("tenant", "s3cret")
        source.update("Renamed", source.settings, source.credential_id, True, "ada")
    # Later starts leave the sources alone, whatever config.ini says.
    again = new_app(tmp_path, **SITE_CONFIG | {"SHAREPOINT_SITE_PATH": "/sites/Other"})
    with again.app_context():
        assert [s.name for s in Source.get_all()] == ["Renamed"]


def test_without_a_site_in_config_nothing_is_seeded(tmp_path):
    app = new_app(tmp_path)
    with app.app_context():
        assert Source.get_all() == [] and Credential.get_all() == []
    with new_app(tmp_path, **SITE_CONFIG).app_context():
        assert Source.get_all() == []  # seeding is a one-off at the first start


def test_migration_010_and_the_seed_give_every_drive_to_the_first_source(tmp_path):
    app = new_app(tmp_path)
    only_010 = tmp_path / "migrations"
    only_010.mkdir()
    shutil.copy(MIGRATIONS / "010_sources.sql", only_010)
    with app.app_context():
        db = get_db()
        db.execute(
            "DROP TABLE source; DROP TABLE credential; DROP TABLE drive;"
            "CREATE TABLE drive (id TEXT PRIMARY KEY, name TEXT NOT NULL, web_url TEXT,"
            " updated_at TEXT NOT NULL);"
            "INSERT INTO drive VALUES ('d1', 'Documents', NULL, 't'), ('d2', 'Forms', NULL, 't');"
            "DELETE FROM db_metadata WHERE key = 'sources_seeded';"
            "UPDATE db_metadata SET value = '9' WHERE key = 'schema_version';"
        )
        migrate_db(only_010)
        assert get_schema_version() == 10
    with new_app(tmp_path, **SITE_CONFIG).app_context():
        source = Source.get_by_key("hearing-care")
        assert source is not None and sorted(source.drive_ids()) == ["d1", "d2"]


# --- one sync over every source --------------------------------------------------------------------


class Site(FakeSharePoint):
    """A site with one library of its own."""

    def __init__(self, drive_id: str, fail: bool = False) -> None:
        super().__init__()
        self.drive = GraphDrive(id=drive_id, name=f"Library {drive_id}", web_url=None)
        self.fail = fail

    def get_drives(self):
        if self.fail:
            raise RuntimeError("401 Unauthorized")
        return [self.drive]


def sharepoint(key: str, **settings) -> Source:
    return Source.create(
        key, KIND_SHAREPOINT, key.title(), {"site_hostname": "h", "site_path": "/p"} | settings, "t"
    )


def runner(sites: dict[str, Site]) -> SyncRunner:
    return SyncRunner(
        connector=lambda source, storage: SyncService(source, sites[source.key], storage),
        storage_service=StorageService(),
    )


def test_a_failing_source_is_recorded_and_the_others_sync(app):
    with app.app_context():
        sharepoint("care")
        sharepoint("people")
        sites = {"care": Site("dc"), "people": Site("dp", fail=True)}
        sites["care"].pages.append([item("a", "a.pdf", None)])
        run = runner(sites).run_sync()
        assert run.status == "completed" and run.files_added == 1
        assert run.error_message == "People: 401 Unauthorized"
        care, people = Source.get_by_key("care"), Source.get_by_key("people")
        assert care is not None and care.last_sync_at and care.last_error is None
        assert people is not None and people.last_error == "401 Unauthorized"
        assert Drive.get_by_id("dc").source_id == care.id  # ty: ignore[possibly-missing-attribute]


def test_a_run_fails_when_every_source_fails(app):
    with app.app_context():
        sharepoint("people")
        run = runner({"people": Site("dp", fail=True)}).run_sync()
        assert run.status == "failed" and "401" in (run.error_message or "")


def test_one_source_can_be_synced_alone(app):
    with app.app_context():
        sharepoint("care")
        sharepoint("people")
        sites = {"care": Site("dc"), "people": Site("dp")}
        sites["people"].pages.append([item("p", "p.pdf", None)])
        runner(sites).run_sync(source_key="people")
        assert [d.name for d in Document.get_all()] == ["p.pdf"]
        with pytest.raises(ValueError):
            runner(sites).run_sync(source_key="nobody")


def test_a_library_belongs_to_one_source(app):
    with app.app_context():
        sharepoint("care")
        sharepoint("copy")
        sites = {"care": Site("same"), "copy": Site("same")}
        sites["care"].pages.append([item("a", "a.pdf", None)])
        run = runner(sites).run_sync()
        assert "belongs to another source" in (run.error_message or "")
        copy = Source.get_by_key("copy")
        assert copy is not None and copy.drive_ids() == []


def test_disabling_a_source_removes_its_documents_and_a_re_enable_reads_afresh(app):
    with app.app_context():
        care = sharepoint("care")
        sites = {"care": Site("dc")}
        sites["care"].pages.append([item("a", "a.pdf", None)])
        runner(sites).run_sync()
        assert DeltaToken.get_by_drive_id("dc") is not None
        care.update(care.name, care.settings, None, False, "ada")
        run = runner(sites).run_sync()
        assert run.files_removed == 1
        assert Document.get_all(include_deleted=False) == []
        assert DeltaToken.get_by_drive_id("dc") is None


def test_the_source_s_filters_apply_to_its_items_only(app):
    with app.app_context():
        sharepoint("care", exclude_extensions=".exe")
        sharepoint("people")
        sites = {"care": Site("dc"), "people": Site("dp")}
        sites["care"].pages.append([item("a", "a.exe", None), item("b", "b.pdf", None)])
        sites["people"].pages.append([item("c", "c.exe", None)])
        runner(sites).run_sync()
        assert sorted(d.name for d in Document.get_all()) == ["b.pdf", "c.exe"]


def test_a_source_signs_in_with_its_credential(app):
    with app.app_context():
        credential = Credential.create("Reader", "t-1", "c-1", "secret", "ada")
        source = Source.create(
            "care",
            KIND_SHAREPOINT,
            "Care",
            {"site_hostname": "h.sharepoint.com", "site_path": "/sites/x"},
            "ada",
            credential.id,
        )
        client = svc.client_for(source)
        assert (client.tenant_id, client.client_id, client.client_secret) == ("t-1", "c-1", "secret")
        assert (client.site_hostname, client.site_path) == ("h.sharepoint.com", "/sites/x")


# --- Admin > Sources ----------------------------------------------------------------------------


@pytest.fixture
def admin(app, signed_in):
    signed_in["user"] = FakeUser("ada", ["clara-admin"])
    return app.test_client()


def test_credentials_keep_their_secret_out_of_the_page(app, admin):
    resp = admin.post(
        "/admin/sources/credentials/new",
        data={"name": "Reader", "tenant_id": "t", "client_id": "c", "client_secret": "hunter2"},
    )
    assert resp.status_code == 302
    with app.app_context():
        credential = Credential.get_by_name("Reader")
    assert credential is not None
    page = admin.get(f"/admin/sources/credentials/{credential.id}").get_data(as_text=True)
    assert "hunter2" not in page and "Stored; leave blank to keep it" in page
    assert "hunter2" not in admin.get("/admin/sources/").get_data(as_text=True)
    admin.post(
        f"/admin/sources/credentials/{credential.id}",
        data={"name": "Reader", "tenant_id": "t2", "client_id": "c", "client_secret": ""},
    )
    with app.app_context():
        kept = Credential.get_by_id(credential.id)
    assert kept is not None and (kept.tenant_id, kept.client_secret) == ("t2", "hunter2")
    page = admin.post(
        "/admin/sources/credentials/new",
        data={"name": "New", "tenant_id": "t", "client_id": "c", "client_secret": ""},
    ).get_data(as_text=True)
    assert "needs its client secret" in page


def test_adding_and_editing_a_sharepoint_source(app, admin):
    with app.app_context():
        credential = Credential.create("Reader", "t", "c", "s", "ada")
    form = {
        "key": "people-and-culture",
        "name": "People and Culture",
        "enabled": "1",
        "credential_id": str(credential.id),
        "site_hostname": "demant.sharepoint.com",
        "site_path": "/sites/PC",
        "include_paths": "/Policies",
    }
    for bad, message in (
        ({"key": "People"}, "lower-case"),
        ({"site_path": ""}, "site host name and site path"),
        ({"credential_id": ""}, "needs a credential"),
    ):
        page = admin.post("/admin/sources/new/sharepoint", data=form | bad).get_data(as_text=True)
        assert "Not added" in page and message in page
    assert admin.post("/admin/sources/new/sharepoint", data=form).status_code == 302
    with app.app_context():
        source = Source.get_by_key("people-and-culture")
    assert source is not None and source.settings["include_paths"] == "/Policies"
    assert "People and Culture" in admin.get("/admin/sources/").get_data(as_text=True)

    page = admin.get("/admin/sources/people-and-culture/edit").get_data(as_text=True)
    assert 'value="/sites/PC"' in page
    admin.post(
        "/admin/sources/people-and-culture/edit", data=form | {"enabled": "", "library": "Policies"}
    )
    with app.app_context():
        edited = Source.get_by_key("people-and-culture")
    assert edited is not None and not edited.enabled and edited.settings["library"] == "Policies"

    resp = admin.post(f"/admin/sources/credentials/{credential.id}/delete", follow_redirects=True)
    assert "sign in with Reader" in resp.get_data(as_text=True)
    admin.post("/admin/sources/people-and-culture/delete")
    with app.app_context():
        assert Source.get_by_key("people-and-culture") is None


def test_sources_are_for_admins_only(app, signed_in):
    signed_in["user"] = FakeUser("sam", ["clara-support"])
    client = app.test_client()
    assert client.get("/admin/sources/").status_code == 403
    assert client.post("/admin/sources/credentials/new", data={}).status_code == 403
    with app.app_context():
        assert SyncRun.get_latest() is None
