"""Folders are recorded by item id and document paths follow them.

Graph's delta feed does not resend a folder's files when the folder is renamed or moved,
so the mirror rebuilds paths from the parent chain.
"""

import pytest

from sharepoint_mirror.models import Document, Folder, Source, SyncEvent
from sharepoint_mirror.models.source import KIND_SHAREPOINT
from sharepoint_mirror.services.storage import StorageService
from sharepoint_mirror.services.sync import SyncRunner, SyncService

from .conftest import DRIVE, FakeSharePoint, deleted, item

TREE = [
    item("root", "root", None, folder=True, is_root=True),
    item("fa", "A", "root", folder=True),
    item("fb", "B", "fa", folder=True),
    # The feed's own path is ignored once the parent folder is known.
    item("d1", "one.pdf", "fb", path="/stale/one.pdf"),
    item("d2", "two.pdf", "root"),
]


@pytest.fixture
def graph() -> FakeSharePoint:
    return FakeSharePoint()


def sync(graph: FakeSharePoint, *pages, **settings):
    """Sync the pages through a SharePoint source with ``settings`` (its filters)."""
    source = Source.get_by_key("site") or Source.create(
        "site", KIND_SHAREPOINT, "Site", {"site_hostname": "x", "site_path": "/s"}, "test"
    )
    source = source.update(source.name, source.settings | settings, None, True, "test")
    graph.pages.extend(pages)
    runner = SyncRunner(
        connector=lambda src, storage: SyncService(src, graph, storage),
        storage_service=StorageService(),
    )
    return runner.run_sync()


def doc(item_id: str) -> Document:
    found = Document.get_by_item_id(item_id, DRIVE.id)
    assert found is not None
    return found


def events(run_id: int) -> list[tuple[str, str]]:
    return [(e.event_type, e.path) for e in SyncEvent.get_by_sync_run(run_id)]


def test_paths_come_from_the_folder_chain(app, graph):
    with app.app_context():
        run = sync(graph, TREE)
        assert doc("d1").path == "/A/B/one.pdf"
        assert doc("d1").parent_item_id == "fb"
        # Added at the right path, not added at the feed's path and then moved.
        assert events(run.id) == [("add", "/A/B/one.pdf"), ("add", "/two.pdf")]
        assert doc("d2").path == "/two.pdf"
        assert {f.sharepoint_item_id: f.path for f in Folder.get_by_drive(DRIVE.id)} == {
            "root": "/",
            "fa": "/A",
            "fb": "/A/B",
        }


def test_a_folder_rename_moves_files_the_feed_did_not_resend(app, graph):
    with app.app_context():
        sync(graph, TREE)
        run = sync(graph, [item("fa", "A2", "root", folder=True)])
        assert doc("d1").path == "/A2/B/one.pdf"
        assert doc("d2").path == "/two.pdf"
        assert events(run.id) == [
            ("modify_remove", "/A/B/one.pdf"),
            ("modify_add", "/A2/B/one.pdf"),
        ]
        assert run.files_modified == 1


def test_a_folder_moved_out_of_include_paths_removes_its_files(app, graph):
    with app.app_context():
        sync(graph, TREE, include_paths="/A")
        assert not doc("d1").is_deleted
        run = sync(graph, [item("fa", "Archive", "root", folder=True)])
        assert doc("d1").is_deleted
        assert events(run.id) == [("remove", "/A/B/one.pdf")]


def test_a_deleted_folder_removes_its_subtree(app, graph):
    with app.app_context():
        sync(graph, TREE)
        run = sync(graph, [deleted("fa")])
        assert doc("d1").is_deleted
        assert not doc("d2").is_deleted
        live = {f.sharepoint_item_id for f in Folder.get_by_drive(DRIVE.id)}
        assert live == {"root"}
        assert events(run.id) == [("remove", "/A/B/one.pdf")]


def test_a_file_under_an_unknown_folder_keeps_the_feeds_path(app, graph):
    with app.app_context():
        sync(graph, [item("d9", "nine.pdf", "nowhere", path="/Elsewhere/nine.pdf")])
        assert doc("d9").path == "/Elsewhere/nine.pdf"


def test_a_full_sync_fills_in_parents_and_corrects_stale_paths(app, graph):
    with app.app_context():
        # Before folders were stored: the document arrived with a path that later went stale.
        sync(graph, [item("d1", "one.pdf", None, path="/Old/one.pdf")])
        assert doc("d1").parent_item_id is None
        run = sync(graph, TREE)
        assert doc("d1").parent_item_id == "fb"
        assert doc("d1").path == "/A/B/one.pdf"
        assert ("modify_add", "/A/B/one.pdf") in events(run.id)


def test_a_moved_file_keeps_its_document(app, graph):
    with app.app_context():
        sync(graph, TREE)
        before = doc("d1").id
        sync(graph, [item("d1", "one.pdf", "root")])
        assert doc("d1").id == before
        assert doc("d1").path == "/one.pdf"
        assert doc("d1").parent_item_id == "root"
