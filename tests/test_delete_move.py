import pytest

from anki_native_agent_mcp import delete_move as dm
from anki_native_agent_mcp.errors import UserError
from anki_native_agent_mcp.store import Store
from anki_native_agent_mcp.sync import Syncer
from tests.conftest import add_basic


class FakeSyncer(Syncer):
    """A real Syncer (journal, export folder) that never talks to AnkiWeb."""

    def __init__(self, tmp_path):
        super().__init__(tmp_path / "state", "key", None)

    @property
    def entries(self):
        return self.journal()


def _ids(col, *fronts, deck="A"):
    return [add_basic(col, f, deck=deck).id for f in fronts]


def _review(col, nid):
    card = col.get_note(nid).cards()[0]
    card.type, card.queue, card.reps, card.ivl, card.due = 2, 2, 3, 5, 10
    col.update_card(card)


def test_delete_preview_then_apply(col, tmp_path):
    col.decks.id("A")
    ids = _ids(col, "one", "two")
    s, sy = Store(col), FakeSyncer(tmp_path)
    p = dm.delete_preview(s, ids, None, False)
    assert p["notes"] == 2 and p["cards"] == 2 and p["decks"] == {"A": 2}
    assert p["reviewed_cards"] == 0 and "error" not in p
    assert col.note_count() == 2  # preview changes nothing
    out = dm.delete_apply(s, ids, None, False, p["confirm_token"], sy)
    assert out["deleted_notes"] == 2 and out["backup"].endswith(".apkg")
    assert col.note_count() == 0
    assert {e["first_field"] for e in sy.entries} == {"one", "two"}
    assert sy.entries[0]["kind"] == "deleted_note" and sy.entries[0]["decks"] == ["A"]


def test_delete_by_query_and_token_pins_the_ids(col, tmp_path):
    col.decks.id("A")
    _ids(col, "one", "two")
    s = Store(col)
    p = dm.delete_preview(s, None, "deck:A", False)
    add_basic(col, "three", deck="A")  # the query now matches more
    with pytest.raises(UserError, match="confirm_token"):
        dm.delete_apply(s, None, "deck:A", False, p["confirm_token"], FakeSyncer(tmp_path))
    assert col.note_count() == 3


def test_edit_after_preview_invalidates_token(col, tmp_path):
    col.decks.id("A")
    (nid,) = _ids(col, "one")
    s = Store(col)
    p = dm.delete_preview(s, [nid], None, False)
    n = col.get_note(nid)
    n["Back"] = "changed"
    col.update_note(n)
    with pytest.raises(UserError, match="confirm_token"):
        dm.delete_apply(s, [nid], None, False, p["confirm_token"], FakeSyncer(tmp_path))


def test_reviewed_notes_need_allow_reviewed(col, tmp_path):
    col.decks.id("A")
    ids = _ids(col, "one", "two")
    _review(col, ids[0])
    s = Store(col)
    p = dm.delete_preview(s, ids, None, False)
    assert p["reviewed_cards"] == 1 and "review history" in p["error"]
    with pytest.raises(UserError, match="review history"):
        dm.delete_apply(s, ids, None, False, p["confirm_token"], FakeSyncer(tmp_path))
    p = dm.delete_preview(s, ids, None, True)
    assert "error" not in p
    dm.delete_apply(s, ids, None, True, p["confirm_token"], FakeSyncer(tmp_path))
    assert col.note_count() == 0


@pytest.mark.parametrize(
    "kwargs,msg",
    [
        ({"note_ids": None, "query": None}, "exactly one"),
        ({"note_ids": [1], "query": "x"}, "exactly one"),
        ({"note_ids": [], "query": None}, "empty"),
        ({"note_ids": [123], "query": None}, "Unknown note"),
        ({"note_ids": None, "query": "("}, "Invalid search"),
    ],
)
def test_delete_argument_errors(col, kwargs, msg):
    with pytest.raises(UserError, match=msg):
        dm.delete_preview(Store(col), kwargs["note_ids"], kwargs["query"], False)


def test_delete_cap(col, monkeypatch):
    monkeypatch.setattr(dm, "MAX_DELETE", 1)
    col.decks.id("A")
    _ids(col, "one", "two")
    with pytest.raises(UserError, match="at most 1"):
        dm.delete_preview(Store(col), None, "deck:A", False)


def _card_ids(col, nids):
    return [c.id for n in nids for c in col.get_note(n).cards()]


def test_move_preview_then_apply(col, tmp_path):
    col.decks.id("A")
    col.decks.id("B")
    ids = _ids(col, "one", "two")
    cids = _card_ids(col, ids)
    _review(col, ids[0])
    s, sy = Store(col), FakeSyncer(tmp_path)
    p = dm.move_preview(s, cids, None, "B", False)
    assert p["cards_to_move"] == 2 and p["from_decks"] == {"A": 2}
    out = dm.move_apply(s, cids, None, "B", False, p["confirm_token"], sy)
    assert out["moved_cards"] == 2
    b = col.decks.id_for_name("B")
    assert all(col.get_card(c).did == b for c in cids)
    assert col.get_card(cids[0]).ivl == 5  # scheduling kept
    assert sy.entries[0] | {"card_id": 0} == {
        "kind": "moved_card",
        "card_id": 0,
        "first_field": "one",
        "from": "A",
        "to": "B",
    }
    again = dm.move_preview(s, cids, None, "B", False)
    assert again["cards_to_move"] == 0 and again["already_there"] == 2


def test_move_creates_deck_only_when_asked(col, tmp_path):
    col.decks.id("A")
    cids = _card_ids(col, _ids(col, "one"))
    s = Store(col)
    with pytest.raises(UserError, match="create_deck"):
        dm.move_preview(s, cids, None, "New", False)
    p = dm.move_preview(s, cids, None, "New", True)
    assert p["creates_deck"]
    dm.move_apply(s, cids, None, "New", True, p["confirm_token"], FakeSyncer(tmp_path))
    assert col.get_card(cids[0]).did == col.decks.id_for_name("New")


def test_move_refuses_filtered_decks(col):
    col.decks.id("A")
    cids = _card_ids(col, _ids(col, "one"))
    fid = col.decks.new_filtered("F")
    s = Store(col)
    with pytest.raises(UserError, match="filtered deck"):
        dm.move_preview(s, cids, None, "F", False)
    col.sched.rebuild_filtered_deck(fid)
    assert col.get_card(cids[0]).odid
    col.decks.id("B")
    with pytest.raises(UserError, match="filtered deck"):
        dm.move_preview(s, cids, None, "B", False)


def test_move_by_query_token_pins_cards(col, tmp_path):
    col.decks.id("A")
    col.decks.id("B")
    _ids(col, "one")
    s = Store(col)
    p = dm.move_preview(s, None, "deck:A", "B", False)
    add_basic(col, "two", deck="A")
    with pytest.raises(UserError, match="confirm_token"):
        dm.move_apply(s, None, "deck:A", "B", False, p["confirm_token"], FakeSyncer(tmp_path))


def test_backup_apkg_brings_the_notes_back(col, tmp_path):
    from anki.collection import ImportAnkiPackageOptions, ImportAnkiPackageRequest

    col.decks.id("A")
    ids = _ids(col, "one", "two")
    _review(col, ids[0])
    s, sy = Store(col), FakeSyncer(tmp_path)
    p = dm.delete_preview(s, ids[:1], None, True)
    first = dm.delete_apply(s, ids[:1], None, True, p["confirm_token"], sy)["backup"]
    p = dm.delete_preview(s, ids[1:], None, False)
    second = dm.delete_apply(s, ids[1:], None, False, p["confirm_token"], sy)["backup"]
    assert first != second  # one file per call, never overwritten
    req = ImportAnkiPackageRequest(
        package_path=first, options=ImportAnkiPackageOptions(with_scheduling=True)
    )
    col.import_anki_package(req)
    (nid,) = col.find_notes("one")
    assert col.get_note(nid).cards()[0].ivl == 5  # scheduling came back


def test_export_failure_deletes_nothing(col, tmp_path, monkeypatch):
    col.decks.id("A")
    ids = _ids(col, "one")
    s, sy = Store(col), FakeSyncer(tmp_path)
    p = dm.delete_preview(s, ids, None, False)

    def boom(**kw):
        raise OSError("disk full")

    monkeypatch.setattr(col, "export_anki_package", boom)
    with pytest.raises(UserError, match="nothing deleted"):
        dm.delete_apply(s, ids, None, False, p["confirm_token"], sy)
    assert col.note_count() == 1 and sy.journal() == []


def test_failed_delete_drops_its_journal_entries(col, tmp_path, monkeypatch):
    col.decks.id("A")
    ids = _ids(col, "one")
    s, sy = Store(col), FakeSyncer(tmp_path)
    sy.record([{"kind": "moved_card", "card_id": 1}])
    p = dm.delete_preview(s, ids, None, False)

    def boom(_ids):
        raise RuntimeError("crash")

    monkeypatch.setattr(col, "remove_notes", boom)
    with pytest.raises(RuntimeError):
        dm.delete_apply(s, ids, None, False, p["confirm_token"], sy)
    assert sy.journal() == [{"kind": "moved_card", "card_id": 1}]


def test_journal_survives_a_torn_line(tmp_path):
    sy = FakeSyncer(tmp_path)
    sy.record([{"a": 1}])
    with open(tmp_path / "state" / "unsynced.jsonl", "a") as fh:
        fh.write('{"torn"')
    sy.record([{"b": 2}])
    assert sy.journal() == [{"a": 1}, {"b": 2}]


def test_reviewed_then_reset_still_counts_as_reviewed(col):
    col.decks.id("A")
    (nid,) = _ids(col, "one")
    card = col.get_note(nid).cards()[0]
    col.sched.set_due_date([card.id], "1")  # writes a revlog entry
    col.sched.schedule_cards_as_new([card.id], restore_position=True, reset_counts=True)
    card.load()
    assert card.type == 0 and card.reps == 0
    p = dm.delete_preview(Store(col), [nid], None, False)
    assert p["reviewed_cards"] == 1 and "error" in p


def test_empty_matches_are_refused(col):
    s = Store(col)
    with pytest.raises(UserError, match="No notes match"):
        dm.delete_preview(s, None, "nomatch", False)
    with pytest.raises(UserError, match="No cards match"):
        dm.move_preview(s, None, "nomatch", "Default", False)


def test_move_under_a_filtered_deck_is_refused(col):
    col.decks.id("A")
    cids = _card_ids(col, _ids(col, "one"))
    col.decks.new_filtered("F")
    with pytest.raises(UserError, match="under it"):
        dm.move_preview(Store(col), cids, None, "F::Child", True)


def test_move_token_pins_card_state(col, tmp_path):
    col.decks.id("A")
    col.decks.id("B")
    cids = _card_ids(col, _ids(col, "one"))
    s = Store(col)
    p = dm.move_preview(s, cids, None, "B", False)
    card = col.get_card(cids[0])
    card.flags = 1
    col.update_card(card)
    with pytest.raises(UserError, match="confirm_token"):
        dm.move_apply(s, cids, None, "B", False, p["confirm_token"], FakeSyncer(tmp_path))


def test_old_deletion_backups_are_pruned(col, tmp_path):
    import os
    import time

    col.decks.id("A")
    sy = FakeSyncer(tmp_path)
    folder = sy.deleted_dir
    folder.mkdir(parents=True)
    old, recent = folder / "deleted-old.apkg", folder / "deleted-recent.apkg"
    for f in (old, recent):
        f.write_bytes(b"x")
    long_ago = time.time() - (dm.KEEP_DELETED_DAYS + 1) * 86400
    os.utime(old, (long_ago, long_ago))
    ids = _ids(col, "one")
    p = dm.delete_preview(Store(col), ids, None, False)
    dm.delete_apply(Store(col), ids, None, False, p["confirm_token"], sy)
    assert not old.exists() and recent.exists() and len(list(folder.glob("*.apkg"))) == 2
