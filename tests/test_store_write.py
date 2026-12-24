import pytest

from anki_native_agent_mcp.errors import UserError
from anki_native_agent_mcp.store import MAX_BATCH, NewNote, Store
from tests.conftest import add_basic


def _nn(front, deck="Fr", **kw):
    return NewNote(deck=deck, note_type="Basic", fields={"Front": front, "Back": "x"}, **kw)


def test_add_notes_success(col):
    col.decks.id("Fr")
    (res,) = Store(col).add_notes([_nn("chien", tags=["animal"])], allow_duplicates=False)
    assert res["ok"] is True and res["index"] == 0
    note = col.get_note(res["note_id"])
    assert note["Front"] == "chien" and note.tags == ["animal"]
    assert col.decks.name(note.cards()[0].did) == "Fr"


def test_add_notes_per_note_errors_do_not_abort_batch(col):
    col.decks.id("Fr")
    results = Store(col).add_notes(
        [
            _nn("ok1"),
            _nn("x", deck="Nope"),
            NewNote(deck="Fr", note_type="NoSuchType", fields={"Front": "a"}),
            NewNote(deck="Fr", note_type="Basic", fields={"Front": "a", "Bogus": "b"}),
            NewNote(deck="Fr", note_type="Basic", fields={"Front": "", "Back": "b"}),
            _nn("ok2"),
        ],
        allow_duplicates=False,
    )
    assert [r["ok"] for r in results] == [True, False, False, False, False, True]
    assert "Unknown deck" in results[1]["error"]
    assert "Unknown note type" in results[2]["error"]
    assert "Bogus" in results[3]["error"] and "Front" in results[3]["error"]
    assert "first field" in results[4]["error"].lower()


def test_duplicate_scoped_to_deck(col):
    add_basic(col, "chat", deck="Fr")
    s = Store(col)
    (same_deck,) = s.add_notes([_nn("chat")], allow_duplicates=False)
    col.decks.id("Other")
    (other_deck,) = s.add_notes([_nn("chat", deck="Other")], allow_duplicates=False)
    (allowed,) = s.add_notes([_nn("chat")], allow_duplicates=True)
    assert same_deck["ok"] is False and "Duplicate" in same_deck["error"]
    assert other_deck["ok"] is True
    assert allowed["ok"] is True


def test_duplicate_check_within_same_batch(col):
    col.decks.id("Fr")
    a, b = Store(col).add_notes([_nn("lune"), _nn("lune")], allow_duplicates=False)
    assert a["ok"] is True and b["ok"] is False


def test_duplicate_check_with_search_metacharacters(col):
    tricky = 'l\'"oeil" *_: (x) <b>y</b>'
    add_basic(col, tricky, deck="Fr")
    add_basic(col, "l'oeil", deck="Fr")
    s = Store(col)
    (dup,) = s.add_notes([_nn(tricky)], allow_duplicates=False)
    (fresh,) = s.add_notes([_nn('l\'"oeil" *_: (z)')], allow_duplicates=False)
    assert dup["ok"] is False
    assert fresh["ok"] is True


def test_batch_limit(col):
    with pytest.raises(UserError, match=str(MAX_BATCH)):
        Store(col).add_notes([_nn(f"w{i}") for i in range(MAX_BATCH + 1)], False)


def test_update_note_fields_and_tags(col):
    n = add_basic(col, "maison", "huose", tags=["a", "b"])
    res = Store(col).update_note(n.id, fields={"Back": "house"}, add_tags=["c"], remove_tags=["a"])
    n.load()
    assert n["Back"] == "house" and n["Front"] == "maison"
    assert sorted(n.tags) == ["b", "c"]
    assert res["note_id"] == n.id and sorted(res["tags"]) == ["b", "c"]


def test_update_note_errors(col):
    n = add_basic(col, "x")
    s = Store(col)
    with pytest.raises(UserError, match="Unknown note"):
        s.update_note(999, fields={"Front": "y"}, add_tags=None, remove_tags=None)
    with pytest.raises(UserError, match="Bogus"):
        s.update_note(n.id, fields={"Bogus": "y"}, add_tags=None, remove_tags=None)


def test_create_deck_idempotent(col):
    s = Store(col)
    first = s.create_deck("Fr::Nouveau")
    again = s.create_deck("Fr::Nouveau")
    assert first["created"] is True and again["created"] is False
    assert first["deck_id"] == again["deck_id"]
    with pytest.raises(UserError):
        s.create_deck("   ")


def test_backend_error_on_one_note_is_reported_not_raised(col, monkeypatch):
    from anki.errors import InvalidInput

    col.decks.id("Fr")
    real_add = col.add_note

    def flaky_add(note, did):
        if note["Front"] == "boom":
            raise InvalidInput("backend rejected note", None, None, None)
        return real_add(note, did)

    monkeypatch.setattr(col, "add_note", flaky_add)
    results = Store(col).add_notes([_nn("ok1"), _nn("boom"), _nn("ok2")], allow_duplicates=False)
    assert [r["ok"] for r in results] == [True, False, True]
    assert "backend rejected note" in results[1]["error"]
