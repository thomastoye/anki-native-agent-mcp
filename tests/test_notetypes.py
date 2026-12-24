import pytest

from anki_native_agent_mcp.errors import UserError
from anki_native_agent_mcp.notetypes import (
    NewTemplate,
    NoteTypes,
    Rename,
    RenameField,
    RenameTemplate,
    SchemaGuard,
    SetCss,
    SetTemplate,
)
from anki_native_agent_mcp.store import Store
from tests.conftest import add_basic


@pytest.fixture
def col(synced_col):
    """Every test here needs a collection as it is after a sync."""
    return synced_col


FRONT = NewTemplate(name="Forward", front="{{Word}}", back="{{FrontSide}}<hr>{{Meaning}}")
REVERSE = NewTemplate(
    name="Reverse",
    front="{{#Reverse}}{{Meaning}}{{/Reverse}}",
    back="{{FrontSide}}<hr>{{Word}}",
)


def nt(col) -> NoteTypes:
    return NoteTypes(Store(col))


def add(col, note_type, deck="Default", **fields):
    note = col.new_note(col.models.by_name(note_type))
    for k, v in fields.items():
        note[k] = v
    col.add_note(note, col.decks.id(deck))
    return note


def make_vocab(col, **kw):
    return nt(col).create(
        "Vocab", ["Word", "Meaning", "Reverse"], [FRONT, REVERSE], css=".card {}", **kw
    )


# -- create -------------------------------------------------------------------


def test_create_note_type_and_cards(col):
    res = make_vocab(col, sort_field="Meaning")
    assert res["name"] == "Vocab" and res["kind"] == "standard"
    assert res["fields"] == ["Word", "Meaning", "Reverse"]
    assert res["templates"] == ["Forward", "Reverse"]
    m = col.models.by_name("Vocab")
    assert m["css"] == ".card {}" and m["sortf"] == 1
    for i in range(3):
        add(col, "Vocab", Word=f"w{i}", Meaning=f"m{i}", Reverse="y")
    assert col.card_count() == 6
    assert not col.schema_changed()


def test_create_cloze(col):
    t = NewTemplate(name="Cloze", front="{{cloze:Text}}", back="{{cloze:Text}}<br>{{Extra}}")
    res = nt(col).create("MyCloze", ["Text", "Extra"], [t], kind="cloze")
    assert res["kind"] == "cloze"
    add(col, "MyCloze", Text="{{c1::a}} {{c2::b}}")
    assert col.card_count() == 2


def test_create_validation(col):
    n = nt(col)
    with pytest.raises(UserError, match="exists"):
        n.create("Basic", ["A"], [NewTemplate(name="T", front="{{A}}", back="")])
    with pytest.raises(UserError, match="Duplicate field"):
        n.create("X", ["A", "A"], [NewTemplate(name="T", front="{{A}}", back="")])
    with pytest.raises(UserError, match="Duplicate template"):
        t = NewTemplate(name="T", front="{{A}}", back="")
        n.create("X", ["A"], [t, t])
    with pytest.raises(UserError, match="at least one template"):
        n.create("X", ["A"], [])
    with pytest.raises(UserError, match="exactly one template"):
        n.create("X", ["A"], [FRONT, REVERSE], kind="cloze")
    with pytest.raises(UserError, match="sort_field"):
        n.create("X", ["A"], [NewTemplate(name="T", front="{{A}}", back="")], sort_field="B")
    with pytest.raises(UserError, match="kind"):
        n.create("X", ["A"], [NewTemplate(name="T", front="{{A}}", back="")], kind="image")
    assert col.models.by_name("X") is None


def test_create_anki_validation_is_reported_cleanly(col):
    with pytest.raises(UserError, match="Field 'Nope' not found") as e:
        nt(col).create("X", ["A"], [NewTemplate(name="T", front="{{Nope}}", back="")])
    assert "<br>" not in str(e.value) and "⁨" not in str(e.value)
    with pytest.raises(UserError, match="field replacement on the front"):
        nt(col).create("X", ["A"], [NewTemplate(name="T", front="static", back="")])
    assert col.models.by_name("X") is None


def test_create_refuses_script_unless_allowed(col):
    t = NewTemplate(name="T", front="{{A}}<script>f()</script>", back="")
    with pytest.raises(UserError, match="JavaScript"):
        nt(col).create("X", ["A"], [t])
    assert nt(col).create("X", ["A"], [t], allow_script=True)["name"] == "X"


# -- update: preview ----------------------------------------------------------


def _vocab_with_notes(col):
    make_vocab(col)
    add(col, "Vocab", deck="Fr", Word="chat", Meaning="cat")
    add(col, "Vocab", deck="Fr", Word="chien", Meaning="dog", Reverse="y")
    add(col, "Vocab", deck="De", Word="Hund", Meaning="dog")


def test_preview_counts_cards_exactly_and_changes_nothing(col):
    _vocab_with_notes(col)
    before = (col.card_count(), dict(col.models.by_name("Vocab")))
    ops = [SetTemplate(op="set_template", template="Reverse", front="{{Meaning}}")]
    p = nt(col).preview("Vocab", ops)
    assert p["cards_to_create"] == {"Reverse": 2}
    assert p["new_cards_by_deck"] == {"Fr": 1, "De": 1}
    assert p["note_count"] == 3 and p["decks"] == ["De", "Fr"]
    assert set(p["sample"]["before"]) == {"Reverse"}
    assert "cat" in p["sample"]["after"]["Reverse"]["question"]
    after = (col.card_count(), dict(col.models.by_name("Vocab")))
    assert after == before
    assert not col.schema_changed()


def test_update_applies_with_token(col):
    _vocab_with_notes(col)
    ops = [
        SetTemplate(op="set_template", template="Reverse", front="{{Meaning}}"),
        SetCss(op="set_css", css=".card { color: red }"),
    ]
    token = nt(col).preview("Vocab", ops)["confirm_token"]
    res = nt(col).update("Vocab", ops, token)
    assert res == {"note_type": "Vocab", "applied": 2, "cards_created": 2}
    m = col.models.by_name("Vocab")
    assert m["css"] == ".card { color: red }" and m["tmpls"][1]["qfmt"] == "{{Meaning}}"
    assert col.card_count() == 6 and not col.schema_changed()


def test_update_refuses_stale_or_mismatched_token(col):
    make_vocab(col)
    ops = [SetCss(op="set_css", css="a{}")]
    token = nt(col).preview("Vocab", ops)["confirm_token"]
    with pytest.raises(UserError, match="confirm_token"):
        nt(col).update("Vocab", [SetCss(op="set_css", css="b{}")], token)
    m = col.models.by_name("Vocab")
    m["css"] = "changed elsewhere"
    col.models.update_dict(m)
    with pytest.raises(UserError, match="confirm_token"):
        nt(col).update("Vocab", ops, token)
    assert col.models.by_name("Vocab")["css"] == "changed elsewhere"


def test_renames(col):
    _vocab_with_notes(col)
    ops = [
        RenameField(op="rename_field", field="Word", new_name="Term"),
        RenameTemplate(op="rename_template", template="Reverse", new_name="Back to front"),
        Rename(op="rename", new_name="Vocabulary"),
    ]
    p = nt(col).preview("Vocab", ops)
    assert p["cards_to_create"] == {} and col.models.by_name("Vocab") is not None
    nt(col).update("Vocab", ops, p["confirm_token"])
    m = col.models.by_name("Vocabulary")
    assert col.models.field_names(m) == ["Term", "Meaning", "Reverse"]
    assert m["tmpls"][0]["qfmt"] == "{{Term}}"
    assert [t["name"] for t in m["tmpls"]] == ["Forward", "Back to front"]
    assert not col.schema_changed()


def test_update_validation(col):
    make_vocab(col)
    n = nt(col)
    cases = [
        ([SetTemplate(op="set_template", template="Nope", front="x")], "Unknown template"),
        ([SetTemplate(op="set_template", template="Forward")], "front and/or back"),
        ([RenameField(op="rename_field", field="Nope", new_name="X")], "Unknown field"),
        ([RenameField(op="rename_field", field="Word", new_name="Meaning")], "exists"),
        ([RenameTemplate(op="rename_template", template="Forward", new_name="Reverse")], "exists"),
        ([Rename(op="rename", new_name="Basic")], "exists"),
        ([SetCss(op="set_css", css="</style><img src=x onerror=f()>")], "JavaScript"),
        ([SetTemplate(op="set_template", template="Forward", front="{{Nope}}")], "not found"),
        ([], "No ops"),
    ]
    for ops, msg in cases:
        with pytest.raises(UserError, match=msg):
            n.preview("Vocab", ops)
    assert col.models.by_name("Vocab")["css"] == ".card {}"
    assert col.undo_status().undo != "Update Note Type"


def test_schema_guard_undoes_a_schema_change(col):
    add_basic(col, "chat")
    m = col.models.by_name("Basic")
    col.models.add_field(m, col.models.new_field("Extra"))
    with pytest.raises(UserError, match="full sync"), SchemaGuard(col):
        col.models.update_dict(m)
    assert col.models.field_names(col.models.by_name("Basic")) == ["Front", "Back"]
    assert not col.schema_changed()


# -- review follow-ups ----------------------------------------------------------


def test_preview_runs_on_a_copy_and_cleans_up(col, tmp_path):
    _vocab_with_notes(col)
    folder = tmp_path / "synced"
    before = sorted(p.name for p in folder.iterdir() if not p.name.endswith(("-wal", "-shm")))
    ops = [SetTemplate(op="set_template", template="Reverse", front="{{Meaning}}")]
    nt(col).preview("Vocab", ops)
    after = sorted(p.name for p in folder.iterdir() if not p.name.endswith(("-wal", "-shm")))
    assert after == before  # no leftover copy
    assert not list(folder.glob("*-shm"))
    assert col.card_count() == 4 and col.note_count() == 3  # still open and unchanged


def test_confirm_refused_when_outcome_changed(col):
    _vocab_with_notes(col)
    ops = [SetTemplate(op="set_template", template="Reverse", front="{{Meaning}}")]
    token = nt(col).preview("Vocab", ops)["confirm_token"]
    add(col, "Vocab", deck="Fr", Word="lune", Meaning="moon")  # one more card would appear
    with pytest.raises(UserError, match="outcome would differ"):
        nt(col).update("Vocab", ops, token)
    assert col.models.by_name("Vocab")["tmpls"][1]["qfmt"] != "{{Meaning}}"


@pytest.mark.parametrize(
    "front",
    [
        "{{Word}}<scr{{^Word}}{{/Word}}ipt>alert(1)</script>",
        "{{Word}}<img src=x on{{#Word}}error{{/Word}}=alert(1)>",
        "{{Word}}<a href='java&#115;cript:f()'>x</a>",
    ],
)
def test_script_guard_sees_through_template_syntax_and_entities(col, front):
    with pytest.raises(UserError, match="JavaScript"):
        nt(col).create("X", ["Word"], [NewTemplate(name="T", front=front, back="")])
    make_vocab(col)
    with pytest.raises(UserError, match="JavaScript"):
        nt(col).preview("Vocab", [SetTemplate(op="set_template", template="Forward", front=front)])


@pytest.mark.parametrize(
    "name", ["Tags", "frontside", "Deck", "a:b", "{x}", "#h", "^x", "/x", 'q"']
)
def test_field_names_anki_would_rewrite_or_shadow_are_refused(col, name):
    t = NewTemplate(name="T", front="{{A}}", back="")
    with pytest.raises(UserError):
        nt(col).create("X", ["A", name], [t])
    make_vocab(col)
    with pytest.raises(UserError):
        nt(col).preview("Vocab", [RenameField(op="rename_field", field="Meaning", new_name=name)])


def test_sort_field_is_stripped(col):
    make_vocab(col, sort_field=" Meaning ")
    assert col.models.by_name("Vocab")["sortf"] == 1


def test_sample_follows_a_rename_in_the_same_call(col):
    _vocab_with_notes(col)
    ops = [
        RenameTemplate(op="rename_template", template="Reverse", new_name="Back"),
        SetTemplate(op="set_template", template="Back", front="{{Meaning}}!"),
    ]
    p = nt(col).preview("Vocab", ops)
    assert "!" in p["sample"]["after"]["Reverse"]["question"]


def test_unsynced_changes_lists_note_types(col):
    import time

    since = time.time() - 1
    make_vocab(col)
    res = Store(col).unsynced_changes(since, 10)
    assert res["counts"]["note_types"] == 1
    assert res["note_types"][0]["name"] == "Vocab" and res["note_types"][0]["kind"] == "added"


def test_preview_reports_and_pins_cards_becoming_blank(col):
    _vocab_with_notes(col)  # chat (no Reverse), chien (Reverse), Hund (no Reverse)
    ops = [
        SetTemplate(op="set_template", template="Forward", front="{{#Reverse}}{{Word}}{{/Reverse}}")
    ]
    p = nt(col).preview("Vocab", ops)
    assert p["cards_becoming_blank"] == {"Forward": 2}
    assert p["blank_cards_by_deck"] == {"Fr": 1, "De": 1} and "Empty Cards" in p["warning"]
    add(col, "Vocab", deck="Fr", Word="lune", Meaning="moon")  # one more would go blank
    with pytest.raises(UserError, match="outcome would differ"):
        nt(col).update("Vocab", ops, p["confirm_token"])


def test_existing_template_script_does_not_block_harmless_edits(col):
    t = NewTemplate(name="T", front="{{A}}<script>reveal()</script>", back="{{A}}")
    nt(col).create("Scripted", ["A"], [t], allow_script=True)
    add(col, "Scripted", A="x")
    p = nt(col).preview("Scripted", [SetCss(op="set_css", css=".card { color: blue }")])
    assert p["confirm_token"]


def test_snapshot_reopens_after_a_failed_copy(col, monkeypatch):
    from anki_native_agent_mcp import notetypes

    make_vocab(col)

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(notetypes.shutil, "copyfile", boom)
    with pytest.raises(OSError):
        nt(col).preview("Vocab", [SetCss(op="set_css", css="a{}")])
    assert col.db and col.models.by_name("Vocab") is not None


def _basic_with_hidden_script(col):
    add_basic(col, "plain", "nothing here")
    # Not the sample note, and past the 600-char cut of the samples.
    add_basic(col, "front", "x" * 700 + "<script>alert(1)</script>")
    return [SetTemplate(op="set_template", template="Card 1", front="{{Front}}{{Back}}")]


def test_new_script_in_any_rendered_card_is_refused(col):
    ops = _basic_with_hidden_script(col)
    # The question gains the script; so does the answer ({{FrontSide}} adds
    # a second copy next to its own {{Back}}).
    with pytest.raises(UserError, match="2 card"):
        nt(col).preview("Basic", ops)
    p = nt(col).preview("Basic", ops, allow_script=True)
    with pytest.raises(UserError, match="JavaScript"):
        nt(col).update("Basic", ops, p["confirm_token"])  # checked again on apply
    nt(col).update("Basic", ops, p["confirm_token"], allow_script=True)
    assert col.models.by_name("Basic")["tmpls"][0]["qfmt"] == "{{Front}}{{Back}}"


def test_new_script_in_a_cloze_card_is_refused(col):
    m = col.models.by_name("Cloze")
    note = col.new_note(m)
    note["Text"] = "{{c1::a}} {{c2::b}}"
    note["Back Extra"] = "<img src=x onerror=alert(1)>"
    col.add_note(note, col.decks.id("Default"))
    back = m["tmpls"][0]["afmt"]
    ops = [
        SetTemplate(
            op="set_template", template=m["tmpls"][0]["name"], front="{{cloze:Text}}{{Back Extra}}"
        )
    ]
    assert "Back Extra" in back  # was only on the answer side before
    with pytest.raises(UserError, match="2 card"):
        nt(col).preview("Cloze", ops)
