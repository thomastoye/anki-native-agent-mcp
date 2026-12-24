import pytest

from anki_native_agent_mcp import batch
from anki_native_agent_mcp.batch import NoteEdit
from anki_native_agent_mcp.errors import UserError
from anki_native_agent_mcp.store import Store, note_hash
from tests.conftest import add_basic

# -- update_notes -------------------------------------------------------------


def test_update_notes_statuses(col):
    a = add_basic(col, "chat", "cat")
    b = add_basic(col, "chien", "dog", tags=["old"])
    c = add_basic(col, "lune", "moon")
    stale = note_hash(col.get_note(c.id))
    c["Back"] = "moon!"
    col.update_note(c)
    res = batch.update_notes(
        Store(col),
        [
            NoteEdit(note_id=a.id, fields={"Back": "a cat"}, expected_hash=note_hash(a)),
            NoteEdit(note_id=b.id, add_tags=["new"], remove_tags=["old"]),
            NoteEdit(note_id=c.id, fields={"Back": "x"}, expected_hash=stale),
            NoteEdit(note_id=a.id + 999, fields={"Back": "x"}),
            NoteEdit(note_id=add_basic(col, "pain").id, fields={"Nope": "x"}),
            NoteEdit(note_id=add_basic(col, "eau", "water").id, fields={"Back": "water"}),
        ],
    )
    assert [r["status"] for r in res] == [
        "updated",
        "updated",
        "conflict",
        "not_found",
        "invalid_field",
        "unchanged",
    ]
    assert col.get_note(a.id)["Back"] == "a cat"
    assert col.get_note(b.id).tags == ["new"]
    assert col.get_note(c.id)["Back"] == "moon!"  # conflict left it alone
    assert res[0]["hash"] == note_hash(col.get_note(a.id))


def test_update_notes_limits(col):
    n = add_basic(col, "chat")
    s = Store(col)
    with pytest.raises(UserError, match="At most 100"):
        batch.update_notes(s, [NoteEdit(note_id=i) for i in range(101)])
    with pytest.raises(UserError, match="characters"):
        batch.update_notes(s, [NoteEdit(note_id=n.id, fields={"Back": "x" * 500_001})])
    with pytest.raises(UserError, match="only once"):
        batch.update_notes(s, [NoteEdit(note_id=n.id), NoteEdit(note_id=n.id)])


# -- find_replace -------------------------------------------------------------


def _decks(col):
    a = add_basic(col, '<img src="old_01.png"> Paris', "capital", deck="Fr")
    b = add_basic(col, "old_02 and OLD_03", "x", deck="Fr::Sub")
    c = add_basic(col, "old_04", "x", deck="De")
    return a, b, c


def test_find_replace_preview_changes_nothing(col):
    a, b, c = _decks(col)
    before = [note_hash(col.get_note(n.id)) for n in (a, b, c)]
    p = batch.find_replace_preview(Store(col), 'deck:"Fr"', "old_", "new_", None, True)
    assert p["notes_matched"] == 2 and p["notes_changed"] == 2 and p["replacements"] == 2
    assert p["decks"] == {"Fr": 1, "Fr::Sub": 1}
    assert p["samples"][0]["before"] == '<img src="old_01.png"> Paris'
    assert p["samples"][0]["after"] == '<img src="new_01.png"> Paris'
    assert [note_hash(col.get_note(n.id)) for n in (a, b, c)] == before


def test_find_replace_apply_with_token(col):
    a, b, c = _decks(col)
    s = Store(col)
    p = batch.find_replace_preview(s, 'deck:"Fr"', "old_", "new_", ["Front"], False)
    assert p["replacements"] == 3  # match_case=False also hits OLD_03
    res = batch.find_replace_apply(
        s, 'deck:"Fr"', "old_", "new_", ["Front"], False, p["confirm_token"]
    )
    assert res == {"notes_changed": 2, "replacements": 3}
    assert col.get_note(b.id)["Front"] == "new_02 and new_03"
    assert col.get_note(c.id)["Front"] == "old_04"  # other deck untouched


def test_find_replace_token_refused_after_change(col):
    a, b, c = _decks(col)
    s = Store(col)
    p = batch.find_replace_preview(s, 'deck:"Fr"', "old_", "new_", None, True)
    b["Back"] = "edited meanwhile"
    col.update_note(b)
    with pytest.raises(UserError, match="confirm_token"):
        batch.find_replace_apply(s, 'deck:"Fr"', "old_", "new_", None, True, p["confirm_token"])
    with pytest.raises(UserError, match="confirm_token"):
        batch.find_replace_apply(s, 'deck:"Fr"', "old_", "NEW_", None, True, p["confirm_token"])
    assert col.get_note(a.id)["Front"].startswith('<img src="old_01')


def test_find_replace_is_literal(col):
    n = add_basic(col, "a.b (x) a+b", "$1 \\1")
    s = Store(col)
    p = batch.find_replace_preview(s, "deck:Default", "a.b (x)", "$0 \\g<0>", None, True)
    batch.find_replace_apply(
        s, "deck:Default", "a.b (x)", "$0 \\g<0>", None, True, p["confirm_token"]
    )
    assert col.get_note(n.id)["Front"] == "$0 \\g<0> a+b"


def test_find_replace_validation(col):
    _decks(col)
    s = Store(col)
    with pytest.raises(UserError, match="query must not be empty"):
        batch.find_replace_preview(s, "  ", "a", "b", None, True)
    with pytest.raises(UserError, match="find must not be empty"):
        batch.find_replace_preview(s, "deck:Fr", "", "b", None, True)
    with pytest.raises(UserError, match="exist on none"):
        batch.find_replace_preview(s, "deck:Fr", "a", "b", ["Frnot"], True)
    with pytest.raises(UserError, match="Invalid search"):
        batch.find_replace_preview(s, "bad:(syntax", "a", "b", None, True)


def test_find_replace_cap(col, monkeypatch):
    monkeypatch.setattr(batch, "MAX_REPLACE_NOTES", 1)
    _decks(col)
    s = Store(col)
    p = batch.find_replace_preview(s, 'deck:"Fr"', "old_", "new_", None, True)
    assert "at most 1" in p["error"]
    with pytest.raises(UserError, match="At most 1"):
        batch.find_replace_apply(s, 'deck:"Fr"', "old_", "new_", None, True, p["confirm_token"])


# -- review follow-ups ----------------------------------------------------------


def test_update_notes_reports_what_anki_stored(col):
    add_basic(col, "x", tags=["Foo"])
    n = add_basic(col, "chat", "cat")
    s = Store(col)
    nfd = "é"  # é, decomposed; Anki stores NFC
    (r,) = batch.update_notes(s, [NoteEdit(note_id=n.id, fields={"Back": nfd}, add_tags=["foo"])])
    stored = col.get_note(n.id)
    assert stored.tags == ["Foo"] and r["hash"] == note_hash(stored)
    (again,) = batch.update_notes(
        s, [NoteEdit(note_id=n.id, add_tags=["x"], expected_hash=r["hash"])]
    )
    assert again["status"] == "updated"  # the returned hash chains without a false conflict
    (empty,) = batch.update_notes(s, [NoteEdit(note_id=n.id, add_tags=[""])])
    assert empty["status"] == "unchanged"


def test_update_notes_refuses_empty_first_field(col):
    n = add_basic(col, "chat")
    (r,) = batch.update_notes(Store(col), [NoteEdit(note_id=n.id, fields={"Front": " "})])
    assert r["status"] == "invalid_field" and col.get_note(n.id)["Front"] == "chat"


def test_misspelt_keys_are_errors():
    from pydantic import ValidationError

    from anki_native_agent_mcp.store import NewNote

    with pytest.raises(ValidationError):
        NoteEdit(note_id=1, tags=["x"])
    with pytest.raises(ValidationError):
        NoteEdit(note_id=1, hash="abc")
    with pytest.raises(ValidationError):
        NewNote(deck="D", note_type="Basic", fields={}, tag=["x"])


def test_find_replace_snippet_shows_every_match_and_markup(col):
    add_basic(col, '<img src="cat.png" alt="cat"> a cat', "x")
    p = batch.find_replace_preview(Store(col), "deck:Default", "cat", "dog", None, True)
    (sample,) = p["samples"]
    assert sample["after"] == '<img src="dog.png" alt="dog"> a dog'
    assert sample["matches_in_markup"] == 2 and sample["replacements"] == 3


def test_find_replace_noop_is_not_a_change(col):
    add_basic(col, "cat", "x")
    s = Store(col)
    p = batch.find_replace_preview(s, "deck:Default", "cat", "cat", None, True)
    assert p["notes_changed"] == 0 and p["replacements"] == 0
    p = batch.find_replace_preview(s, "deck:Default", "CAT", "cat", None, False)
    assert p["notes_changed"] == 0


def test_find_replace_field_list_checks(col):
    add_basic(col, "cat", "cat")
    s = Store(col)
    with pytest.raises(UserError, match="fields is empty"):
        batch.find_replace_preview(s, "deck:Default", "cat", "dog", [], True)
    p = batch.find_replace_preview(s, "deck:Default", "cat", "dog", ["Front", "Front"], True)
    assert p["replacements"] == 1


def test_find_replace_refuses_emptying_first_field_and_long_text(col):
    add_basic(col, "cat", "x")
    s = Store(col)
    with pytest.raises(UserError, match="empty first field"):
        batch.find_replace_preview(s, "deck:Default", "cat", "", None, True)
    with pytest.raises(UserError, match="limited"):
        batch.find_replace_preview(s, "deck:Default", "cat", "x" * 10_001, None, True)


def test_find_replace_warns_about_cloze_numbers(col):
    note = col.new_note(col.models.by_name("Cloze"))
    note["Text"] = "{{c2::Paris}}"
    col.add_note(note, 1)
    p = batch.find_replace_preview(Store(col), "note:Cloze", "c2::", "c3::", None, True)
    assert "cloze numbers" in p["warning"]


def test_update_notes_hundred_in_one_call(col):
    notes = [add_basic(col, f"w{i}") for i in range(100)]
    res = batch.update_notes(
        Store(col), [NoteEdit(note_id=n.id, fields={"Back": f"b{i}"}) for i, n in enumerate(notes)]
    )
    assert {r["status"] for r in res} == {"updated"}
    assert col.get_note(notes[99].id)["Back"] == "b99"


def test_find_replace_refuses_growth_before_building_it(col):
    add_basic(col, "e" * 1000, "x")
    with pytest.raises(UserError, match="too long"):
        batch.find_replace_preview(Store(col), "deck:*", "e", "y" * 10_000, None, True)


def test_find_replace_stops_building_over_the_cap(col, monkeypatch):
    monkeypatch.setattr(batch, "MAX_REPLACE_NOTES", 2)
    for i in range(5):
        add_basic(col, f"chat {i}", "x")
    p = batch.find_replace_preview(Store(col), "deck:*", "chat", "chien", None, True)
    assert p["notes_changed"] == 5 and "at most 2" in p["error"]
    with pytest.raises(UserError, match="At most 2"):
        batch.find_replace_apply(Store(col), "deck:*", "chat", "chien", None, True, "x")


def test_find_replace_snippet_is_linear_on_markup_heavy_fields(col):
    import time

    add_basic(col, "a<b>" * 40_000 + "<" * 40_000, "x")
    t0 = time.monotonic()
    # (Over 10,000 tags is too much markup to check for script.)
    batch.find_replace_preview(Store(col), "deck:*", "a", "c", None, True, allow_script=True)
    assert time.monotonic() - t0 < 5


def test_find_replace_ignores_untouched_big_fields_and_no_op_matches(col, monkeypatch):
    add_basic(col, "colour", "x" * 600_000)
    p = batch.find_replace_preview(Store(col), "deck:*", "colour", "color", None, True)
    assert p["notes_changed"] == 1
    monkeypatch.setattr(batch, "MAX_REPLACE_NOTES", 1)
    add_basic(col, "Paris", "y")
    p = batch.find_replace_preview(Store(col), "deck:*", "PARIS", "Paris", None, False)
    assert p["notes_changed"] == 0 and "error" not in p
