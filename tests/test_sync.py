import os
import time

import pytest
from anki.sync import SyncAuth
from anki.sync_pb2 import SyncStatusResponse

from anki_native_agent_mcp.errors import SyncRefused, SyncUnavailable
from anki_native_agent_mcp.sync import Syncer
from tests.conftest import DEAD_ENDPOINT, add_basic, full_sync, open_col


@pytest.fixture
def desktop(tmp_path, sync_server):
    """Another client (the user's desktop) that owns the AnkiWeb collection."""
    hkey = sync_server.login()
    c = open_col(tmp_path / "desktop")
    add_basic(c, "chat", "cat")
    full_sync(c, hkey, sync_server.endpoint, upload=True)
    yield c
    c.close()


def _syncer(tmp_path, sync_server, user="u", password="p"):
    return Syncer(tmp_path / "state", sync_server.login(user, password), sync_server.endpoint)


def test_bootstrap_full_download(tmp_path, sync_server, desktop):
    box = open_col(tmp_path / "box")
    s = _syncer(tmp_path, sync_server)
    assert s.sync(box)["outcome"] == "full_download"
    assert box.card_count() == 1
    assert s.sync(box)["outcome"] == "synced"


def test_normal_sync_both_ways(tmp_path, sync_server, desktop):
    from anki.sync import SyncAuth

    box = open_col(tmp_path / "box")
    s = _syncer(tmp_path, sync_server)
    s.sync(box)
    add_basic(box, "from box")
    s.sync(box)
    auth = SyncAuth(hkey=sync_server.login(), endpoint=sync_server.endpoint)
    desktop.sync_collection(auth, False)
    assert desktop.card_count() == 2


def test_refuses_full_upload(tmp_path, sync_server):
    box = open_col(tmp_path / "box")
    add_basic(box, "only on box")
    s = _syncer(tmp_path, sync_server, user="v", password="q")  # empty account
    with pytest.raises(SyncRefused, match="upload"):
        s.sync(box)


def test_schema_change_elsewhere_downloads_when_clean(tmp_path, sync_server, desktop):
    box = open_col(tmp_path / "box")
    s = _syncer(tmp_path, sync_server)
    s.sync(box)
    m = desktop.models.by_name("Basic")
    desktop.models.add_field(m, desktop.models.new_field("Extra"))
    desktop.models.update_dict(m)
    full_sync(desktop, sync_server.login(), sync_server.endpoint, upload=True)
    assert s.sync(box)["outcome"] == "full_download"
    assert "Extra" in box.models.field_names(box.models.by_name("Basic"))


def test_unreachable_is_sync_unavailable(col, tmp_path):
    # A bad key is SyncUnavailable too: test_failed_bootstrap_leaves_no_collection_and_retries.
    s = Syncer(tmp_path / "state", "k", DEAD_ENDPOINT)
    s.mark_dirty()
    with pytest.raises(SyncUnavailable):
        s.sync(col)
    assert s.dirty and s.seconds_since_success() is None  # a failure clears nothing


def _schema_change_uploaded(desktop, sync_server):
    m = desktop.models.by_name("Basic")
    desktop.models.add_field(m, desktop.models.new_field("Extra"))
    desktop.models.update_dict(m)
    full_sync(desktop, sync_server.login(), sync_server.endpoint, upload=True)


def test_mark_dirty_records_first_write_time(tmp_path):
    s = Syncer(tmp_path / "state", "k", None)
    assert s.dirty_since() is None
    s.mark_dirty()
    assert Syncer(tmp_path / "state", "k", None).dirty is True  # persisted across restarts
    first = s.dirty_since()
    assert abs(first - time.time()) < 5
    flag = tmp_path / "state" / "dirty"
    os.utime(flag, (first + 9999, first + 9999))  # a restore/copy moving the mtime
    s.mark_dirty()  # a later write must not refresh it either
    assert s.dirty_since() == first
    flag.write_text("")  # flag from before the time was written: mtime fallback
    os.utime(flag, (first - 100, first - 100))
    assert s.dirty_since() == first - 100


def test_force_pull_discards_and_downloads(tmp_path, sync_server, desktop):
    box = open_col(tmp_path / "box")
    s = _syncer(tmp_path, sync_server)
    s.sync(box)
    s.mark_dirty()
    add_basic(box, "doomed")
    _schema_change_uploaded(desktop, sync_server)
    with pytest.raises(SyncRefused, match="unsynced_changes"):
        s.sync(box)
    assert s.dirty is True and box.find_notes("doomed")  # the refusal discarded nothing
    res = s.force_pull(box)
    assert res["outcome"] == "full_download" and "warning" not in res
    assert not box.find_notes("doomed")
    assert "Extra" in box.models.field_names(box.models.by_name("Basic"))
    assert s.dirty is False
    auth = SyncAuth(hkey=sync_server.login(), endpoint=sync_server.endpoint)
    assert box.sync_status(auth).required == SyncStatusResponse.NO_CHANGES
    backup = tmp_path / "state" / "backups"
    assert res["backup"].startswith(str(backup)) and res["backup"].endswith(".colpkg")
    assert [p.name for p in backup.iterdir()] == [os.path.basename(res["backup"])]


def test_force_pull_without_full_sync_required_still_overwrites(tmp_path, sync_server, desktop):
    box = open_col(tmp_path / "box")
    s = _syncer(tmp_path, sync_server)
    s.sync(box)
    s.mark_dirty()
    add_basic(box, "would merge fine")
    # Offline first: the failed pull discards nothing.
    s.endpoint = DEAD_ENDPOINT
    with pytest.raises(SyncUnavailable, match="Full download failed"):
        s.force_pull(box)
    assert box.find_notes("would merge fine") and s.dirty is True
    s.endpoint = sync_server.endpoint
    assert s.force_pull(box)["outcome"] == "full_download"
    assert not box.find_notes("would merge fine")  # discarded, not uploaded
    assert box.card_count() == 1


def test_backup_is_reused_when_nothing_changed(col, tmp_path):
    """A second force pull must still name a backup (Anki skips writing one)."""
    s = Syncer(tmp_path / "state", "k", None)
    add_basic(col, "x")
    first, reused = s.backup(col)
    assert first is not None and first.exists() and not reused
    assert s.backup(col) == (first, True)
    add_basic(col, "y")
    third, reused = s.backup(col)
    assert not reused  # a change is backed up anew


def test_force_pull_against_empty_account_warns(tmp_path, sync_server, desktop):
    box = open_col(tmp_path / "box")
    s = _syncer(tmp_path, sync_server)
    s.sync(box)
    s.mark_dirty()
    add_basic(box, "x")
    empty = _syncer(tmp_path, sync_server, user="v", password="q")
    res = empty.force_pull(box)  # the download succeeds and yields an empty collection
    assert res["outcome"] == "full_download" and "empty" in res["warning"]
    assert box.card_count() == 0 and os.path.exists(res["backup"])


@pytest.mark.parametrize("automatic", [True, False])
def test_restore_collection_backup(col, tmp_path, automatic):
    from anki._backend import RustBackend

    s = Syncer(tmp_path / "state", "k", None)
    add_basic(col, "before")
    if automatic:
        s.auto_backup(col)
        (backup,) = (tmp_path / "state/backups/auto").glob("*.colpkg")
    else:
        backup, _ = s.backup(col)
    add_basic(col, "after")
    dest = tmp_path / "restored"
    dest.mkdir()
    RustBackend().import_collection_package(
        col_path=str(dest / "collection.anki2"),
        backup_path=str(backup),
        media_folder=str(dest / "collection.media"),
        media_db=str(dest / "collection.media.db2"),
    )
    restored = open_col(dest)
    try:
        assert restored.card_count() == 1
        assert restored.find_notes("before")
        assert not restored.find_notes("after")
    finally:
        restored.close()


def test_refuse_plaintext_redirect(tmp_path):
    s = Syncer(tmp_path, "k", None)
    with pytest.raises(SyncUnavailable):
        s._follow_redirect("http://sync.example/")
    assert s.endpoint is None
