"""restructure_note_type / change_note_type end to end against the local
sync server: the service full-uploads, and a second client (desktop) then
needs a full download. The preview logic alone is tested at the end on a
local collection that only looks synced (no server)."""

import pytest
from anki.sync import SyncAuth
from anki.sync_pb2 import SyncCollectionResponse

from anki_native_agent_mcp import schema
from anki_native_agent_mcp.errors import UserError
from anki_native_agent_mcp.notetypes import SetCss
from anki_native_agent_mcp.schema import (
    AddField,
    AddTemplate,
    RemoveField,
    RemoveTemplate,
    RepositionField,
)
from anki_native_agent_mcp.service import AnkiService
from anki_native_agent_mcp.store import Store
from anki_native_agent_mcp.sync import Syncer
from tests.conftest import DEAD_ENDPOINT, add_basic, full_sync, mark_synced, open_col


@pytest.fixture
def desktop(tmp_path, sync_server):
    c = open_col(tmp_path / "desktop")
    c.decks.id("Fr")
    add_basic(c, "chat", "cat", deck="Fr")
    add_basic(c, "chien", "", deck="Fr")
    full_sync(c, sync_server.login(), sync_server.endpoint, upload=True)
    yield c
    c.close()


@pytest.fixture
def service(tmp_path, sync_server, desktop):
    syncer = Syncer(tmp_path / "state", sync_server.login(), sync_server.endpoint)
    svc = AnkiService(tmp_path / "state" / "collection.anki2", syncer, auto_sync_after_seconds=0)
    svc.start()
    yield svc
    svc.close()


def _restructure(service, ops, **kw):
    args = dict(
        dry_run=True,
        confirm_token=None,
        allow_script=False,
        allow_card_loss=False,
        allow_data_loss=False,
    )
    args.update(kw)
    return service.restructure_note_type("Basic", ops, **args)


def _desktop_needs_download(desktop, sync_server):
    auth = SyncAuth(hkey=sync_server.login(), endpoint=sync_server.endpoint)
    out = desktop.sync_collection(auth, False)
    assert out.required in (SyncCollectionResponse.FULL_SYNC, SyncCollectionResponse.FULL_DOWNLOAD)
    full_sync(desktop, sync_server.login(), sync_server.endpoint, upload=False)


REVERSE = AddTemplate(op="add_template", name="Reverse", front="{{Back}}", back="{{Front}}")


def test_restructure_previews_then_full_uploads(service, desktop, sync_server):
    # A review made on another device must survive the full upload.
    (cid,) = desktop.find_cards("chat")
    card = desktop.get_card(cid)
    card.type, card.queue, card.ivl, card.due, card.reps = 2, 2, 9, 100, 3
    desktop.update_card(card)
    desktop.sync_collection(
        SyncAuth(hkey=sync_server.login(), endpoint=sync_server.endpoint), False
    )
    # Data loss without consent: refused at apply too, before anything is marked.
    drop = [RemoveField(op="remove_field", field="Back")]
    p = _restructure(service, drop)["result"]
    with pytest.raises(UserError, match="allow_data_loss"):
        _restructure(service, drop, dry_run=False, confirm_token=p["confirm_token"])
    assert service.syncer.pending_upload() is None and not service.syncer.dirty

    p = _restructure(service, [REVERSE])["result"]
    assert p["cards_to_create"] == {"Reverse": 1}  # "chien" has an empty Back
    assert "Download" in p["warning"] and p["note_count"] == 2
    assert service._col.card_count() == 2  # nothing changed yet
    out = _restructure(service, [REVERSE], dry_run=False, confirm_token=p["confirm_token"])
    assert out["sync"] == "full_upload" and out["result"]["uploaded"] is True
    assert out["result"]["backup"].endswith(".colpkg")
    assert service._col.card_count() == 3 and not service.syncer.dirty
    assert service.syncer.pending_upload() is None

    _desktop_needs_download(desktop, sync_server)
    assert [t["name"] for t in desktop.models.by_name("Basic")["tmpls"]] == ["Card 1", "Reverse"]
    assert desktop.card_count() == 3
    assert desktop.get_card(cid).reps == 3 and desktop.get_card(cid).ivl == 9
    # Afterwards the server syncs normally again.
    assert service.sync_now()["outcome"] == "synced"


def test_token_refused_after_a_change_on_another_device(service, desktop, sync_server):
    p = _restructure(service, [REVERSE])["result"]
    add_basic(desktop, "oiseau", "bird", deck="Fr")
    desktop.sync_collection(
        SyncAuth(hkey=sync_server.login(), endpoint=sync_server.endpoint), False
    )
    with pytest.raises(UserError, match="confirm_token"):
        _restructure(service, [REVERSE], dry_run=False, confirm_token=p["confirm_token"])
    assert service.syncer.pending_upload() is None and not service.syncer.dirty


def _fail_uploads(monkeypatch, also_rollback=False):
    """Make the real upload (and optionally the rollback) hit a dead endpoint,
    so Anki goes through its real failure path."""
    real_upload, real_rollback = Syncer.full_upload, Syncer.rollback_upload

    def dead(real):
        def call(self, col):
            saved, self.endpoint = self.endpoint, DEAD_ENDPOINT
            try:
                return real(self, col)
            finally:
                self.endpoint = saved

        return call

    monkeypatch.setattr(Syncer, "full_upload", dead(real_upload))
    if also_rollback:
        monkeypatch.setattr(Syncer, "rollback_upload", dead(real_rollback))


def _desktop_syncs_normally(desktop, sync_server):
    auth = SyncAuth(hkey=sync_server.login(), endpoint=sync_server.endpoint)
    out = desktop.sync_collection(auth, False)
    assert out.required in (
        SyncCollectionResponse.NO_CHANGES,
        SyncCollectionResponse.NORMAL_SYNC,
    ), out.required


def test_failed_upload_rolls_back(service, desktop, sync_server, monkeypatch):
    ops = [AddField(op="add_field", name="Notes")]
    p = _restructure(service, ops)["result"]
    _fail_uploads(monkeypatch)
    out = _restructure(service, ops, dry_run=False, confirm_token=p["confirm_token"])
    assert out["result"]["uploaded"] is False and "rolled back" in out["result"]["error"]
    col = service._col
    assert "Notes" not in col.models.field_names(col.models.by_name("Basic"))
    assert service.syncer.pending_upload() is None and not service.syncer.dirty
    _desktop_syncs_normally(desktop, sync_server)
    assert service.sync_now()["outcome"] == "synced"


def test_failed_rollback_is_finished_by_the_next_sync(service, desktop, sync_server, monkeypatch):
    ops = [AddField(op="add_field", name="Notes")]
    p = _restructure(service, ops)["result"]
    _fail_uploads(monkeypatch, also_rollback=True)
    out = _restructure(service, ops, dry_run=False, confirm_token=p["confirm_token"])
    assert "rollback failed" in out["result"]["error"]
    assert service.syncer.pending_upload()
    # Offline writes are refused while the rollback is pending.
    service.syncer.endpoint = DEAD_ENDPOINT
    with pytest.raises(UserError, match="unreachable"):
        service.create_deck("New")
    service.syncer.endpoint = sync_server.endpoint
    res = service.sync_now()
    assert res["outcome"].startswith("full_download (discarded")
    col = service._col
    assert "Notes" not in col.models.field_names(col.models.by_name("Basic"))
    assert service.syncer.pending_upload() is None
    _desktop_syncs_normally(desktop, sync_server)


def test_remote_change_just_before_apply_aborts(service, desktop, sync_server, monkeypatch):
    p = _restructure(service, [REVERSE])["result"]
    real_backup = Syncer.backup

    def backup_while_desktop_syncs(self, col):
        add_basic(desktop, "late", "x", deck="Fr")
        desktop.sync_collection(
            SyncAuth(hkey=sync_server.login(), endpoint=sync_server.endpoint), False
        )
        return real_backup(self, col)

    monkeypatch.setattr(Syncer, "backup", backup_while_desktop_syncs)
    with pytest.raises(UserError, match="AnkiWeb changed"):
        _restructure(service, [REVERSE], dry_run=False, confirm_token=p["confirm_token"])
    assert service.syncer.pending_upload() is None and not service.syncer.dirty
    assert len(service._col.models.by_name("Basic")["tmpls"]) == 1


def _change(service, **kw):
    args = dict(
        note_ids=None,
        query='"note:Basic"',
        to_note_type="Basic (optional reversed card)",
        field_map=None,
        template_map=None,
        dry_run=True,
        confirm_token=None,
        allow_script=False,
        allow_card_loss=False,
        allow_data_loss=False,
    )
    args.update(kw)
    return service.change_note_type(**args)


def test_change_note_type_keeps_cards_and_maps_by_name(service, desktop, sync_server):
    col = service._col
    (cid,) = [c for c in col.find_cards("chat")]
    card = col.get_card(cid)
    card.type, card.queue, card.ivl, card.due, card.reps = 2, 2, 7, 100, 4
    col.update_card(card)
    service.sync_now()

    p = _change(service)["result"]
    assert p["field_map"] == {"Front": "Front", "Back": "Back", "Add Reverse": None}
    assert p["template_map"] == {"Card 1": "Card 1", "Card 2": None}
    assert "error" not in p and p["notes"] == 2
    out = _change(service, dry_run=False, confirm_token=p["confirm_token"])
    assert out["result"]["uploaded"] and out["result"]["notes_changed"] == 2
    card = col.get_card(cid)
    assert card.ivl == 7 and card.reps == 4
    assert card.note().note_type()["name"] == "Basic (optional reversed card)"

    _desktop_needs_download(desktop, sync_server)
    assert desktop.get_card(cid).ivl == 7
    # Filling the trigger field afterwards syncs normally.
    note = col.get_card(cid).note()
    note["Add Reverse"] = "y"
    col.update_note(note)
    assert len(note.cards()) == 2
    assert service.sync_now()["outcome"] == "synced"


def test_upload_that_arrived_despite_an_error_is_reported_as_uploaded(
    service, desktop, sync_server, monkeypatch
):
    ops = [AddField(op="add_field", name="Notes")]
    p = _restructure(service, ops)["result"]
    real = Syncer.full_upload

    def upload_then_lose_confirmation(self, col):
        real(self, col)
        raise RuntimeError("connection reset")

    monkeypatch.setattr(Syncer, "full_upload", upload_then_lose_confirmation)
    out = _restructure(service, ops, dry_run=False, confirm_token=p["confirm_token"])
    assert out["result"]["uploaded"] is True and "confirmation lost" in out["result"]["note"]
    assert "Download" in out["result"]["warning"]
    _desktop_needs_download(desktop, sync_server)
    assert "Notes" in desktop.models.field_names(desktop.models.by_name("Basic"))


def test_change_note_type_rollback_reports_not_kept(service, desktop, sync_server, monkeypatch):
    p = _change(service)["result"]
    _fail_uploads(monkeypatch)
    out = _change(service, dry_run=False, confirm_token=p["confirm_token"])
    assert out["result"]["uploaded"] is False and "rolled back" in out["result"]["error"]
    (nid,) = service._col.find_notes("chat")
    assert service._col.get_note(nid).note_type()["name"] == "Basic"


# -- preview logic, no server -------------------------------------------------


@pytest.fixture
def local(synced_col):
    """The desktop's collection as it is after a sync."""
    c = synced_col
    c.decks.id("Fr")
    add_basic(c, "chat", "cat", deck="Fr")
    add_basic(c, "chien", "", deck="Fr")
    mark_synced(c)
    return c


def _preview(col, ops, name="Basic", allow_card_loss=False, allow_data_loss=False):
    return schema.restructure_preview(
        Store(col), name, ops, False, allow_card_loss, allow_data_loss
    )


def _change_preview(col, **kw):
    args = dict(
        note_ids=None,
        query='"note:Basic"',
        to_note_type="Basic (optional reversed card)",
        field_map=None,
        template_map=None,
        allow_script=False,
        allow_card_loss=False,
        allow_data_loss=False,
    )
    args.update(kw)
    return schema.change_preview(Store(col), **args)


def test_data_and_card_loss_need_consent(local):
    ops = [RemoveField(op="remove_field", field="Back")]
    p = _preview(local, ops)
    assert p["notes_losing_data"] == 1 and "allow_data_loss" in p["error"]
    assert "error" not in _preview(local, ops, allow_data_loss=True)
    schema.restructure_apply(Store(local), "Basic", ops, False)
    assert local.models.field_names(local.models.by_name("Basic")) == ["Front"]

    rev = "Basic (and reversed card)"
    for front in ("un", "deux"):
        n = local.new_note(local.models.by_name(rev))
        n["Front"], n["Back"] = front, "x"
        local.add_note(n, local.decks.id("Fr"))
    mark_synced(local)
    drop = [RemoveTemplate(op="remove_template", template="Card 1")]
    p = _preview(local, drop, name=rev)
    assert p["cards_to_delete"] == {"Card 1": 2} and "allow_card_loss" in p["error"]
    assert "error" not in _preview(local, drop, name=rev, allow_card_loss=True)


def test_null_field_and_template_ids_still_count_as_loss(tmp_path):
    """Note types made by older Anki versions can have null ids."""
    c = open_col(tmp_path / "old")
    m = c.models.by_name("Basic (and reversed card)")
    for x in m["flds"] + m["tmpls"]:
        x["id"] = None
    c.models.update_dict(m)
    note = c.new_note(m)
    note["Front"], note["Back"] = "a", "b"
    c.add_note(note, 1)
    mark_synced(c)
    try:
        assert c.models.by_name("Basic (and reversed card)")["flds"][1]["id"] is None
        ops = [
            RemoveField(op="remove_field", field="Back"),
            RemoveTemplate(op="remove_template", template="Card 2"),
        ]
        p = _preview(c, ops, name="Basic (and reversed card)")
        assert p["notes_losing_data"] == 1 and p["cards_to_delete"] == {"Card 2": 1}
        assert "allow_card_loss" in p["error"] and "allow_data_loss" in p["error"]
    finally:
        c.close()


def test_non_structural_ops_are_refused(local):
    with pytest.raises(UserError, match="update_note_type"):
        _preview(local, [SetCss(op="set_css", css=".card { color: red }")])


def test_script_in_new_template_refused(local):
    ops = [AddTemplate(op="add_template", name="X", front="{{Front}}<script>x()</script>", back="")]
    with pytest.raises(UserError, match="JavaScript"):
        _preview(local, ops)


def test_validation(local):
    with pytest.raises(UserError, match="out of range"):
        _preview(local, [RepositionField(op="reposition_field", field="Back", position=5)])
    with pytest.raises(UserError, match="exists"):
        _preview(local, [AddField(op="add_field", name="Front")])
    with pytest.raises(UserError, match="No ops"):
        _preview(local, [])


def test_restructure_token_pins_card_state(local):
    p = _preview(local, [REVERSE])
    (cid,) = local.find_cards("chat")
    card = local.get_card(cid)
    card.reps += 1
    local.update_card(card)
    assert _preview(local, [REVERSE])["confirm_token"] != p["confirm_token"]


def test_change_note_type_refusals(local):
    with pytest.raises(UserError, match="cloze"):
        _change_preview(local, to_note_type="Cloze")
    with pytest.raises(UserError, match="already"):
        _change_preview(local, to_note_type="Basic")
    with pytest.raises(UserError, match="unknown target"):
        _change_preview(local, field_map={"Nope": "Front"})
    p = _change_preview(local, field_map={"Back": None})
    assert p["unmapped_old_fields"] == ["Back"] and "allow_data_loss" in p["error"]
    p = _change_preview(local, template_map={"Card 1": None})
    assert p["cards_to_delete"] == {"Card 1": 2} and p["reviewed_cards_to_delete"] == 0
    assert "allow_card_loss" in p["error"]


def test_change_note_type_refuses_mixed_types(local):
    n = local.new_note(local.models.by_name("Basic (and reversed card)"))
    n["Front"], n["Back"] = "x", "y"
    local.add_note(n, local.decks.id("Fr"))
    with pytest.raises(UserError, match="different note types"):
        _change_preview(local, query="deck:Fr")


def test_change_token_pins_card_deck_and_review_state(local):
    """The service refuses a token that differs from a fresh preview's
    (test_token_refused_after_a_change_on_another_device)."""
    p = _change_preview(local)
    (cid,) = local.find_cards("chat")
    local.set_deck([cid], local.decks.id("Elsewhere"))
    p2 = _change_preview(local)
    assert p2["confirm_token"] != p["confirm_token"] and "Elsewhere" in p2["decks"]
    card = local.get_card(cid)
    card.reps += 1
    local.update_card(card)
    assert _change_preview(local)["confirm_token"] != p2["confirm_token"]
