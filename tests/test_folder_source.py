"""A folder source: the files of a directory under SOURCES_ROOT, with links from a manifest."""

import json
import os
from pathlib import Path

import pytest

from sharepoint_mirror.models import Document, Source, SyncEvent
from sharepoint_mirror.models.source import KIND_FOLDER
from sharepoint_mirror.services import sources as svc
from sharepoint_mirror.services.storage import StorageService
from sharepoint_mirror.services.sync import SyncRunner


@pytest.fixture
def root(app, tmp_path) -> Path:
    root = tmp_path / "sources"
    (root / "hi-qms").mkdir(parents=True)
    app.config["SOURCES_ROOT"] = str(root)
    return root / "hi-qms"


def write(folder: Path, rel: str, text: str, mtime: float | None = None) -> None:
    path = folder / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def manifest(folder: Path, links: dict) -> None:
    (folder / "manifest.json").write_text(json.dumps({"files": links}))


def qms(**settings) -> Source:
    return Source.get_by_key("hi-qms") or Source.create(
        "hi-qms", KIND_FOLDER, "HI QMS", {"folder": "hi-qms"} | settings, "ada"
    )


def sync():
    source = qms()
    run = SyncRunner(storage_service=StorageService()).run_sync()
    return run, Source.get_by_key(source.key)


def docs(live_only: bool = True) -> dict[str, Document]:
    return {d.path: d for d in Document.get_by_drive("folder:hi-qms", include_deleted=not live_only)}


def events(run_id: int) -> list[tuple[str, str]]:
    return sorted((e.event_type, e.path) for e in SyncEvent.get_by_sync_run(run_id))


def test_files_become_documents_with_the_manifests_links(app, root):
    write(root, "Procedures/QP-01.pdf", "one")
    write(root, "QP-02.pdf", "two")
    write(root, ".hidden", "x")
    manifest(root, {"Procedures/QP-01.pdf": {"url": "https://www.hiqms.com/doc/1"}})
    with app.app_context():
        run, source = sync()
        assert run.status == "completed" and run.files_added == 2
        found = docs()
        assert sorted(found) == ["/Procedures/QP-01.pdf", "/QP-02.pdf"]
        assert found["/Procedures/QP-01.pdf"].web_url == "https://www.hiqms.com/doc/1"
        assert found["/QP-02.pdf"].web_url is None
        assert found["/QP-02.pdf"].name == "QP-02.pdf"
        assert source is not None and source.last_error is None
        assert source.drive_ids() == ["folder:hi-qms"]


def test_an_untouched_file_is_not_read_again_and_a_changed_one_is(app, root):
    write(root, "a.pdf", "first", mtime=1_700_000_000)
    with app.app_context():
        sync()
        blob_before = docs()["/a.pdf"].file_blob_id
        run, _ = sync()
        assert (run.files_unchanged, run.files_modified, run.bytes_downloaded) == (1, 0, 0)

        write(root, "a.pdf", "first", mtime=1_700_000_100)  # touched, same content
        run, _ = sync()
        assert run.files_unchanged == 1 and docs()["/a.pdf"].file_blob_id == blob_before

        write(root, "a.pdf", "second version", mtime=1_700_000_200)
        run, _ = sync()
        assert run.files_modified == 1
        assert docs()["/a.pdf"].file_blob_id != blob_before
        assert events(run.id) == [("modify_add", "/a.pdf"), ("modify_remove", "/a.pdf")]


def test_a_file_gone_is_removed_and_one_back_is_restored(app, root):
    write(root, "a.pdf", "a")
    write(root, "b.pdf", "b")
    with app.app_context():
        sync()
        (root / "a.pdf").unlink()
        run, _ = sync()
        assert run.files_removed == 1 and sorted(docs()) == ["/b.pdf"]
        removed = docs(live_only=False)["/a.pdf"]
        write(root, "a.pdf", "a")
        run, _ = sync()
        assert run.files_added == 1 and sorted(docs()) == ["/a.pdf", "/b.pdf"]
        assert docs()["/a.pdf"].id == removed.id  # the same document, so its settings stay


def test_a_rename_is_a_removal_and_an_addition(app, root):
    write(root, "old.pdf", "x")
    with app.app_context():
        sync()
        (root / "old.pdf").rename(root / "new.pdf")
        run, _ = sync()
        assert events(run.id) == [("add", "/new.pdf"), ("remove", "/old.pdf")]


def test_a_manifest_edit_changes_the_link_only(app, root):
    write(root, "a.pdf", "a")
    manifest(root, {"a.pdf": {"url": "https://www.hiqms.com/old"}})
    with app.app_context():
        sync()
        manifest(root, {"a.pdf": {"url": "https://www.hiqms.com/new"}})
        run, _ = sync()
        assert run.files_modified == 1 and run.bytes_downloaded == 0
        assert docs()["/a.pdf"].web_url == "https://www.hiqms.com/new"
        manifest(root, {})
        sync()
        assert not docs()["/a.pdf"].web_url


def test_only_web_links_are_taken(app, root):
    write(root, "a.pdf", "a")
    write(root, "b.pdf", "b")
    manifest(
        root,
        {"a.pdf": {"url": "javascript:alert(1)"}, "b.pdf": {"url": "file:///etc/passwd"}},
    )
    with app.app_context():
        run, _ = sync()
        assert run.files_added == 2
        assert {d.web_url for d in docs().values()} == {None}


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        (lambda root: root.rmdir(), "does not exist"),
        (lambda root: None, "holds no files"),
        (lambda root: (root / "manifest.json").write_text("{not json"), "cannot be read"),
        (lambda root: (root / "manifest.json").write_text("[]"), 'no "files" object'),
    ],
)
def test_a_folder_that_cannot_be_read_changes_nothing(app, root, setup, message):
    with app.app_context():
        write(root, "a.pdf", "a")
        sync()
        (root / "a.pdf").unlink()
        setup(root)
        run, source = sync()
        assert run.status == "failed" and message in (run.error_message or "")
        assert source is not None and message in (source.last_error or "")
        assert sorted(docs()) == ["/a.pdf"]  # not removed


def test_symbolic_links_are_not_followed(app, root, tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_text("secret")
    write(root, "a.pdf", "a")
    (root / "link.txt").symlink_to(outside)
    with app.app_context():
        sync()
        assert sorted(docs()) == ["/a.pdf"]


def test_the_source_s_filters_apply(app, root):
    write(root, "a.pdf", "a")
    write(root, "b.docx", "b")
    write(root, "Manuals/drafts/c.pdf", "c")
    with app.app_context():
        qms(include_extensions=".pdf", path_patterns="!**/drafts/**")
        run, _ = sync()
        assert sorted(docs()) == ["/a.pdf"] and run.files_skipped == 2


# --- the folder setting ----------------------------------------------------------------------------


def test_the_folder_must_stay_under_the_root(app, root):
    with app.app_context():
        for bad in ("../elsewhere", "hi-qms/../../x", ""):
            with pytest.raises(svc.SourceError):
                svc.clean_folder(bad)
        assert svc.clean_folder("/hi-qms/") == "hi-qms"
        assert svc.clean_folder("/etc") == "etc"  # a leading slash still means under the root


@pytest.mark.parametrize(
    ("kind", "keys"),
    [(KIND_FOLDER, svc.FOLDER_TEXT_KEYS), ("sharepoint", svc.SHAREPOINT_TEXT_KEYS)],
)
def test_the_form_has_a_field_for_every_setting(app, root, signed_in, kind, keys):
    from .conftest import FakeUser

    signed_in["user"] = FakeUser("ada", ["clara-admin"])
    page = app.test_client().get(f"/admin/sources/new/{kind}").get_data(as_text=True)
    for key in ("key", "name", "enabled", *keys):
        assert f'name="{key}"' in page, key


def test_a_folder_source_s_edit_form_shows_its_folder(app, root, signed_in):
    from .conftest import FakeUser

    signed_in["user"] = FakeUser("ada", ["clara-admin"])
    with app.app_context():
        qms()
    page = app.test_client().get("/admin/sources/hi-qms/edit").get_data(as_text=True)
    assert 'name="folder" value="hi-qms"' in page
    assert str(root.parent) in page  # the sources root, where the folder is looked for


def test_adding_a_folder_source_on_the_page(app, root, signed_in):
    from .conftest import FakeUser

    signed_in["user"] = FakeUser("ada", ["clara-admin"])
    client = app.test_client()
    assert "Add a folder" in client.get("/admin/sources/").get_data(as_text=True)
    page = client.post(
        "/admin/sources/new/folder", data={"key": "hi-qms", "name": "HI QMS", "folder": "../x"}
    ).get_data(as_text=True)
    assert "Not added" in page and "under the sources root" in page
    resp = client.post(
        "/admin/sources/new/folder",
        data={"key": "hi-qms", "name": "HI QMS", "folder": "hi-qms", "enabled": "1"},
    )
    assert resp.status_code == 302
    page = client.get("/admin/sources/").get_data(as_text=True)
    assert "hi-qms under the sources root" in page
