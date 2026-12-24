import threading

import pytest
from anki.sync import SyncAuth

from anki_native_agent_mcp.errors import SyncRefused, SyncUnavailable, UserError
from anki_native_agent_mcp.service import AnkiService
from anki_native_agent_mcp.store import NewNote
from anki_native_agent_mcp.sync import Syncer
from tests.conftest import DEAD_ENDPOINT, add_basic, full_sync, mark_synced, open_col


@pytest.fixture
def desktop(tmp_path, sync_server):
    c = open_col(tmp_path / "desktop")
    c.decks.id("Fr")
    add_basic(c, "chat", "cat", deck="Fr")
    full_sync(c, sync_server.login(), sync_server.endpoint, upload=True)
    yield c
    c.close()


@pytest.fixture
def clock():
    return [1000.0]


@pytest.fixture
def service(tmp_path, sync_server, desktop, clock):
    syncer = Syncer(
        tmp_path / "state", sync_server.login(), sync_server.endpoint, clock=lambda: clock[0]
    )
    svc = AnkiService(tmp_path / "state" / "collection.anki2", syncer, auto_sync_after_seconds=300)
    svc.start()
    yield svc
    svc.close()


def _desktop_sync(desktop, sync_server):
    auth = SyncAuth(hkey=sync_server.login(), endpoint=sync_server.endpoint)
    desktop.sync_collection(auth, False)


def _schema_change_uploaded(desktop, sync_server):
    m = desktop.models.by_name("Basic")
    desktop.models.add_field(m, desktop.models.new_field("Extra"))
    desktop.models.update_dict(m)
    full_sync(desktop, sync_server.login(), sync_server.endpoint, upload=True)


def test_reads_auto_sync_only_after_threshold(service, desktop, sync_server, clock):
    add_basic(desktop, "chien", deck="Fr")
    _desktop_sync(desktop, sync_server)
    first = service.search_cards("deck:Fr", 10)  # bootstrap synced at t=1000 -> skip
    assert first["sync"].startswith("skipped") and first["result"]["total"] == 1
    # unsynced_changes syncs even inside the window: a sync that succeeds
    # means there is nothing to lose.
    res = service.unsynced_changes(10)
    assert res["sync"] == "synced" and res["result"]["counts"] == {
        "notes": 0,
        "decks": 0,
        "note_types": 0,
        "deleted_notes": 0,
        "moved_cards": 0,
    }
    assert service.search_cards("deck:Fr", 10)["result"]["total"] == 2
    add_basic(desktop, "oiseau", deck="Fr")
    _desktop_sync(desktop, sync_server)
    assert service.search_cards("deck:Fr", 10)["sync"].startswith("skipped")
    clock[0] += 301
    second = service.search_cards("deck:Fr", 10)
    assert second["sync"] == "synced" and second["result"]["total"] == 3


def test_concurrent_reads_and_full_download_are_serialized(service, desktop, sync_server):
    _schema_change_uploaded(desktop, sync_server)
    errors: list[BaseException] = []

    def reader():
        try:
            for _ in range(20):
                service.search_cards("deck:Fr", 10)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=reader) for _ in range(4)]
    for t in threads:
        t.start()
    assert service.sync_now()["outcome"] == "full_download"  # while readers run
    for t in threads:
        t.join()
    assert errors == []


def test_failed_bootstrap_leaves_no_collection_and_retries(tmp_path, sync_server, desktop):
    path = tmp_path / "b" / "collection.anki2"
    bad = AnkiService(path, Syncer(tmp_path / "b", "not-a-key", sync_server.endpoint), 300)
    with pytest.raises(SyncUnavailable):
        bad.start()
    assert not path.exists()
    # Left over after the user wiped the collection to recover: a fresh
    # bootstrap has nothing local to lose, so the flag must not block it.
    (tmp_path / "b" / "dirty").touch()
    good = AnkiService(path, Syncer(tmp_path / "b", sync_server.login(), sync_server.endpoint), 300)
    good.start()
    try:
        assert good.search_cards("deck:Fr", 10)["result"]["total"] == 1
        assert good.syncer.dirty is False
    finally:
        good.close()


def _offline_add(service, front):
    service.syncer.endpoint = DEAD_ENDPOINT
    res = service.add_notes([NewNote(deck="Fr", note_type="Basic", fields={"Front": front})], False)
    assert res["result"][0]["ok"] is True and res["sync"].startswith("pending")


def test_preview_then_force_pull_after_refused_full_sync(service, desktop, sync_server):
    _offline_add(service, "soleil")
    assert service.syncer.dirty is True  # the pending write stays dirty
    service.syncer.endpoint = sync_server.endpoint
    _schema_change_uploaded(desktop, sync_server)
    # A schema change elsewhere must not wipe the pending note: syncs and
    # writes are refused until the person decides.
    with pytest.raises(SyncRefused):
        service.sync_now()
    with pytest.raises(SyncRefused):
        service.create_deck("Nouveau")
    assert not any(d["name"] == "Nouveau" for d in service.list_decks()["result"])
    assert service.syncer.dirty is True
    res = service.unsynced_changes(10)
    assert res["sync"].startswith("failed: AnkiWeb requires a full sync")
    (note,) = res["result"]["notes"]
    assert note["fields"]["Front"] == "soleil" and note["kind"] == "added"
    assert note["deck"] == "Fr" and res["result"]["counts"]["notes"] == 1
    out = service.force_pull(res["result"]["confirm_token"])
    assert out["outcome"] == "full_download" and out["discarded"] == {
        "notes": 1,
        "decks": 0,
        "note_types": 0,
        "deleted_notes": 0,
        "moved_cards": 0,
    }
    assert out["backup"].endswith(".colpkg")
    assert service.search_notes("soleil", 10)["result"]["total"] == 0
    assert service.sync_now()["outcome"] == "synced"  # a normal sync works again
    assert service.syncer.dirty is False


# -- note types (proposal 002, step 2) ---------------------------------------


def test_create_and_update_note_type_sync_normally(service, desktop, sync_server):
    from anki_native_agent_mcp.notetypes import NewTemplate, SetCss, SetTemplate

    templates = [
        NewTemplate(name="Forward", front="{{Word}}", back="{{Meaning}}"),
        NewTemplate(name="Reverse", front="{{#Reverse}}{{Meaning}}{{/Reverse}}", back="{{Word}}"),
    ]
    res = service.create_note_type(
        "Vocab", ["Word", "Meaning", "Reverse"], templates, "standard", None, None, False
    )
    assert res["sync"] == "synced"
    service.add_notes(
        [NewNote(deck="Fr", note_type="Vocab", fields={"Word": "chat", "Meaning": "cat"})],
        False,
    )
    ops = [
        SetTemplate(op="set_template", template="Reverse", front="{{Meaning}}"),
        SetCss(op="set_css", css=".card { color: red }"),
    ]
    preview = service.update_note_type("Vocab", ops, True, None, False)
    assert preview["sync"] == "synced" and not service.syncer.dirty
    assert preview["result"]["cards_to_create"] == {"Reverse": 1}
    _desktop_sync(desktop, sync_server)
    assert desktop.card_count() == 2  # chat (desktop) + chat Forward; preview leaked nothing
    m = desktop.models.by_name("Vocab")
    assert m["css"] != ".card { color: red }" and m["tmpls"][1]["qfmt"] != "{{Meaning}}"

    with pytest.raises(UserError, match="dry_run=true first"):
        service.update_note_type("Vocab", ops, False, None, False)
    token = preview["result"]["confirm_token"]
    res = service.update_note_type("Vocab", ops, False, token, False)
    assert res["sync"] == "synced" and res["result"]["cards_created"] == 1
    _desktop_sync(desktop, sync_server)
    desktop.models._clear_cache()  # the earlier by_name() result is cached
    m = desktop.models.by_name("Vocab")
    assert m["css"] == ".card { color: red }" and desktop.card_count() == 3


# -- batch edits (proposal 002, step 3) --------------------------------------


def test_update_notes_and_find_replace_sync(service, desktop, sync_server):
    from anki_native_agent_mcp.batch import NoteEdit

    (rec,) = service.search_notes("chat", 10)["result"]["notes"]
    res = service.update_notes(
        [NoteEdit(note_id=rec["note_id"], fields={"Back": "a cat"}, expected_hash=rec["hash"])]
    )
    assert res["sync"] == "synced" and res["result"][0]["status"] == "updated"

    with pytest.raises(UserError, match="dry_run=true first"):
        service.find_replace("deck:Fr", "cat", "kitten", None, True, False, None)
    preview = service.find_replace("deck:Fr", "cat", "kitten", None, True, True, None)
    assert preview["result"]["notes_changed"] == 1 and not service.syncer.dirty
    token = preview["result"]["confirm_token"]
    res = service.find_replace("deck:Fr", "cat", "kitten", None, True, False, token)
    assert res["sync"] == "synced" and res["result"]["replacements"] == 1
    assert not service.syncer.dirty
    _desktop_sync(desktop, sync_server)
    nid = desktop.find_notes("chat")[0]
    assert desktop.get_note(nid)["Back"] == "a kitten"


def _wait_media(service, timeout=20):
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with service._lock:
            if service.syncer.media_status(service._col) != "syncing":
                return
        time.sleep(0.05)
    raise AssertionError("media sync did not finish")


def test_media_reaches_ankiweb_and_back(service, desktop, sync_server):
    from anki_native_agent_mcp.media import MediaFile

    auth = SyncAuth(hkey=sync_server.login(), endpoint=sync_server.endpoint)
    desktop.media.write_data("from_desktop.png", b"desk")
    desktop.sync_media(auth)
    while desktop.media_sync_status().active:
        threading.Event().wait(0.05)

    out = service.store_media([MediaFile(filename="_x.svg", text="<svg/>")], False)
    assert out["result"][0]["status"] == "created"
    # store_media ran a media sync to completion before storing.
    assert service._col.media.have("from_desktop.png")
    _wait_media(service)
    assert service.syncer.media_status(service._col) == "synced"

    desktop.sync_media(auth)
    while desktop.media_sync_status().active:
        threading.Event().wait(0.05)
    assert desktop.media.have("_x.svg")


def test_quiesce_marks_interrupted_and_resume_restarts(tmp_path, sync_server, desktop):
    from anki_native_agent_mcp.sync import quiesce_media
    from tests.conftest import open_col

    auth = SyncAuth(hkey=sync_server.login(), endpoint=sync_server.endpoint)
    for i in range(1500):
        desktop.media.write_data(f"f{i}.txt", f"file {i}".encode())
    desktop.sync_media(auth)
    while desktop.media_sync_status().active:
        threading.Event().wait(0.05)

    c = open_col(tmp_path / "m")
    full_sync(c, sync_server.login(), sync_server.endpoint, upload=False)
    syncer = Syncer(tmp_path / "ms", sync_server.login(), sync_server.endpoint)
    syncer.start_media_sync(c)
    if not c.media_sync_status().active:
        c.close()
        pytest.skip("media sync finished before it could be interrupted")
    quiesce_media(c)
    assert syncer.media_status(c) == "interrupted"
    syncer.resume_media_sync(c)
    status = syncer.finish_media_sync(c, 60)
    assert status == "synced", status
    assert c.media.have("f1499.txt")
    c.close()


def test_delete_and_move_sync_to_ankiweb_and_refuse_offline(service, desktop, sync_server):
    service.sync_now()
    (nid,) = desktop.find_notes("chat")
    p = service.move_cards(None, "chat", "Default", False, True, None)["result"]
    with pytest.raises(UserError, match="dry_run"):
        service.move_cards(None, "chat", "Default", False, False, None)

    service.syncer.endpoint = DEAD_ENDPOINT
    with pytest.raises(UserError, match="unreachable"):
        service.move_cards(None, "chat", "Default", False, False, p["confirm_token"])
    assert not service.syncer.dirty

    service.syncer.endpoint = sync_server.endpoint
    out = service.move_cards(None, "chat", "Default", False, False, p["confirm_token"])
    assert out["sync"] == "synced" and out["result"]["moved_cards"] == 1
    p = service.delete_notes([nid], None, False, True, None)["result"]
    out = service.delete_notes([nid], None, False, False, p["confirm_token"])
    assert out["sync"] == "synced" and out["result"]["backup"].endswith(".apkg")
    assert service.syncer.journal() == []
    _desktop_sync(desktop, sync_server)
    assert desktop.find_notes("chat") == []


# -- no server ----------------------------------------------------------------


@pytest.fixture
def offline(tmp_path):
    """A service whose collection exists (so start() does not bootstrap) and
    whose AnkiWeb is unreachable: reads report failed, writes pending."""
    state = tmp_path / "off"
    c = open_col(state)
    c.decks.id("Fr")
    add_basic(c, "chat", "cat", deck="Fr")
    mark_synced(c)  # note type previews need a synced-looking collection
    c.close()

    def make(**kw):
        svc = AnkiService(state / "collection.anki2", Syncer(state, "k", DEAD_ENDPOINT, **kw), 300)
        svc.start()
        made.append(svc)
        return svc

    made: list[AnkiService] = []
    yield make
    for svc in made:
        svc.close()


def test_bootstrap_refuses_empty_ankiweb(tmp_path):
    class EmptyAnkiWeb(Syncer):
        def sync(self, col):
            return {"outcome": "synced"}  # nothing downloaded: AnkiWeb has no cards

    path = tmp_path / "s" / "collection.anki2"
    svc = AnkiService(path, EmptyAnkiWeb(tmp_path / "s", "k", None), 300)
    with pytest.raises(RuntimeError, match="empty"):
        svc.start()
    assert not path.exists()


def test_failed_write_leaves_the_dirty_flag_as_it_was(offline):
    svc = offline()
    with pytest.raises(UserError):
        svc.update_note(1, {"Front": "x"}, None, None)
    # So a full sync AnkiWeb asks for later is not refused because of it.
    assert svc.syncer.dirty is False
    # Offline, so the pre-write sync cannot clear the flag of the earlier change.
    _offline_add(svc, "soleil")
    assert svc.syncer.dirty is True
    with pytest.raises(UserError):
        svc.update_note(1, {"Front": "x"}, None, None)
    assert svc.syncer.dirty is True


def test_force_pull_refuses_stale_token(offline):
    svc = offline()
    _offline_add(svc, "un")
    token = svc.unsynced_changes(10)["result"]["confirm_token"]
    _offline_add(svc, "deux")
    with pytest.raises(UserError, match="confirm_token"):
        svc.force_pull(token)
    assert svc.search_notes("un or deux", 10)["result"]["total"] == 2
    assert svc.unsynced_changes(10)["result"]["counts"]["notes"] == 2


def test_note_type_preview_offline_does_not_mark_dirty(offline):
    from anki_native_agent_mcp.notetypes import SetCss

    svc = offline()
    res = svc.update_note_type("Basic", [SetCss(op="set_css", css="a{}")], True, None, False)
    assert res["sync"].startswith("failed") and res["result"]["confirm_token"]
    assert not svc.syncer.dirty


def test_store_media_refused_until_media_synced(offline, monkeypatch):
    from anki_native_agent_mcp.media import MediaFile

    svc = offline()
    monkeypatch.setattr(svc.syncer, "finish_media_sync", lambda col, t: "syncing")
    with pytest.raises(UserError, match="not in sync"):
        svc.store_media([MediaFile(filename="a.txt", text="x")], False)
    assert not svc._col.media.have("a.txt")
    assert not svc.syncer.dirty


def test_media_sync_off(offline):
    assert offline(sync_media=False).list_media("*", 10, 0)["media"] == "off"


def test_quiesce_keeps_a_finished_runs_failure(col, tmp_path):
    from anki_native_agent_mcp.sync import quiesce_media

    syncer = Syncer(tmp_path / "ms", "k", DEAD_ENDPOINT)
    syncer.start_media_sync(col)
    # Let it fail without polling: any status read, ours included, consumes
    # the error. Refused at once, it fails within milliseconds.
    threading.Event().wait(0.5)
    quiesce_media(col)  # reads (and so consumes) the background error
    assert syncer.media_status(col).startswith("failed"), syncer.media_status(col)


def test_media_failure_is_reported_even_when_a_new_run_starts(col, tmp_path):
    syncer = Syncer(tmp_path / "ms", "k", DEAD_ENDPOINT)
    syncer.start_media_sync(col)
    threading.Event().wait(0.5)  # as above: no polling
    # The failure is collected by the next start, which begins a new run.
    syncer.start_media_sync(col)
    status = syncer.media_status(col)
    assert "previous run failed" in status or status.startswith("failed"), status
    assert "previous run" not in syncer.media_status(col)  # reported once


def test_automatic_backups_keep_the_newest(tmp_path, col):
    import os

    syncer = Syncer(tmp_path / "s", "key", None, auto_backup_keep=2)
    folder = tmp_path / "s" / "backups" / "auto"
    folder.mkdir(parents=True)
    for i in range(3):
        f = folder / f"old-{i}.colpkg"
        f.write_bytes(b"x")
        os.utime(f, (1000 + i, 1000 + i))
    syncer.auto_backup(col)
    left = sorted(p.name for p in folder.glob("*.colpkg"))
    assert len(left) == 2 and "old-2.colpkg" in left and not any(n == "old-0.colpkg" for n in left)
    off = Syncer(tmp_path / "t", "key", None, auto_backup_keep=0)
    off.auto_backup(col)
    assert not (tmp_path / "t" / "backups" / "auto").exists()


def test_force_pull_backup_is_not_lost_to_an_auto_backup(tmp_path, col):
    """The automatic backup before a write already holds the current state,
    so Anki skips the force pull's own; the one used is copied out of
    backups/auto, where rotation would delete it."""
    syncer = Syncer(tmp_path / "s", "key", None)
    add_basic(col, "soleil")
    syncer.auto_backup(col)
    (auto,) = (tmp_path / "s" / "backups" / "auto").glob("*.colpkg")
    path, reused = syncer.backup(col)
    assert reused and path.parent == tmp_path / "s" / "backups" and path.name == auto.name
    auto.unlink()  # rotated away
    assert path.exists()
