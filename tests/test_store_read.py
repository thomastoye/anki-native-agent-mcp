import json
import time

import pytest

from anki_native_agent_mcp.errors import UserError
from anki_native_agent_mcp.render import FieldView
from anki_native_agent_mcp.store import MAX_LIMIT, Store, note_hash
from anki_native_agent_mcp.sync import Syncer
from tests.conftest import add_basic


def test_list_decks_and_note_types(col):
    col.decks.id("Fr::A")
    s = Store(col)
    names = [d["name"] for d in s.list_decks()]
    assert names == sorted(names) and {"Default", "Fr", "Fr::A"} <= set(names)
    basic = next(nt for nt in s.list_note_types() if nt["name"] == "Basic")
    assert basic["fields"] == ["Front", "Back"]


def test_search_cards_returns_card_records(col):
    n = add_basic(col, "chat", "cat", deck="Fr", tags=["animal"])
    res = Store(col).search_cards('deck:"Fr"', limit=10)
    assert res["total"] == 1 and res["truncated"] is False
    (card,) = res["cards"]
    assert card["note_id"] == n.id
    assert res["decks"] == {card["deck_id"]: "Fr"}
    assert card["note_type"] == "Basic"
    assert card["fields"] == {"Front": "chat", "Back": "cat"}
    assert card["tags"] == ["animal"]
    assert card["queue"] == "new"
    assert "fields_truncated" not in card  # empty lists are omitted
    assert {"card_id", "reps", "lapses", "interval", "due"} <= card.keys()


def test_search_truncates_and_clamps_limit(col):
    for i in range(5):
        add_basic(col, f"w{i}")
    s = Store(col)
    res = s.search_cards("deck:Default", limit=2)
    assert (res["total"], res["truncated"], len(res["cards"])) == (5, True, 2)
    assert len(s.search_cards("deck:Default", limit=0)["cards"]) == 1
    assert MAX_LIMIT == 1000


def test_search_notes(col):
    n = add_basic(col, "pain", "bread")
    res = Store(col).search_notes("pain", limit=10)
    assert res["notes"] == [
        {
            "note_id": n.id,
            "note_type": "Basic",
            "fields": {"Front": "pain", "Back": "bread"},
            "card_ids": list(n.card_ids()),
            "mod": col.get_note(n.id).mod,
            "hash": note_hash(col.get_note(n.id)),
        }
    ]


def test_invalid_search_is_user_error(col):
    with pytest.raises(UserError, match="Invalid search"):
        Store(col).search_cards("bad:(syntax", limit=10)


def test_todays_queue_respects_new_limit_and_includes_subdecks(col):
    did = col.decks.id("Fr")
    conf = col.decks.config_dict_for_deck_id(did)
    conf["new"]["perDay"] = 3
    col.decks.update_config(conf)
    for i in range(4):
        add_basic(col, f"a{i}", deck="Fr")
    for i in range(4):
        add_basic(col, f"b{i}", deck="Fr::Sub")
    add_basic(col, "other", deck="Default")
    res = Store(col).todays_queue("Fr", limit=100)
    assert res["deck"] == "Fr"
    assert res["counts"] == {"new": 3, "learning": 0, "review": 0}
    assert len(res["cards"]) == 3
    assert all(c["queue"] == "new" for c in res["cards"])
    assert all(res["decks"][c["deck_id"]].startswith("Fr") for c in res["cards"])
    assert set(res["decks"].values()) <= {"Fr", "Fr::Sub"}  # only decks on this page


def test_todays_queue_truncates(col):
    for i in range(5):
        add_basic(col, f"x{i}", deck="Fr")
    res = Store(col).todays_queue("Fr", limit=2)
    assert len(res["cards"]) == 2 and res["truncated"] is True


def test_todays_queue_unknown_deck(col):
    with pytest.raises(UserError, match="Unknown deck"):
        Store(col).todays_queue("Nope", limit=10)


def test_todays_queue_deck_with_punctuation(col):
    add_basic(col, "y", deck='5000 Most Common French Words Pt. 2::[A. 1] "q"')
    res = Store(col).todays_queue("5000 Most Common French Words Pt. 2", limit=10)
    assert len(res["cards"]) == 1


def test_todays_queue_leaves_current_deck_unchanged(col):
    add_basic(col, "z", deck="Fr")
    before = col.decks.get_current_id()
    Store(col).todays_queue("Fr", limit=10)
    assert col.decks.get_current_id() == before


def test_search_cards_paginates_with_next_offset(col):
    for i in range(5):
        add_basic(col, f"p{i}")
    s = Store(col)
    seen = []
    offset = 0
    while offset is not None:
        page = s.search_cards("deck:Default", limit=2, offset=offset)
        assert page["total"] == 5 and page["offset"] == offset
        assert page["returned"] == len(page["cards"])
        assert page["truncated"] is (page["next_offset"] is not None)
        seen += [c["card_id"] for c in page["cards"]]
        offset = page["next_offset"]
    assert len(seen) == 5 == len(set(seen))


def test_search_notes_paginates(col):
    for i in range(3):
        add_basic(col, f"n{i}")
    page = Store(col).search_notes("deck:Default", limit=2, offset=2)
    assert (page["returned"], page["next_offset"], page["truncated"]) == (1, None, False)


def test_todays_queue_paginates_in_study_order(col):
    for i in range(5):
        add_basic(col, f"q{i}", deck="Fr")
    s = Store(col)
    first = s.todays_queue("Fr", limit=3)
    rest = s.todays_queue("Fr", limit=3, offset=first["next_offset"])
    whole = s.todays_queue("Fr", limit=10)
    assert first["next_offset"] == 3 and rest["next_offset"] is None
    ids = [c["card_id"] for c in first["cards"] + rest["cards"]]
    assert ids == [c["card_id"] for c in whole["cards"]]


def test_card_records_use_field_view(col):
    add_basic(col, "<b>maison</b>", "<i>" + "house " * 1000 + "</i>")
    (card,) = Store(col).search_cards("maison", limit=5, view=FieldView(max_card_chars=200))[
        "cards"
    ]
    assert card["fields"]["Front"] == "maison"
    assert card["fields_truncated"] == ["Back"]
    assert len(card["fields"]["Back"]) < 260
    (raw,) = Store(col).search_cards(
        "maison", limit=5, view=FieldView(fields=["Front"], strip_html=False)
    )["cards"]
    assert raw["fields"] == {"Front": "<b>maison</b>"} and "fields_truncated" not in raw


def test_empty_fields_and_tags_are_omitted(col):
    add_basic(col, "seul", "")
    (card,) = Store(col).search_cards("seul", limit=5)["cards"]
    assert card["fields"] == {"Front": "seul"} and "tags" not in card
    (note,) = Store(col).search_notes("seul", limit=5)["notes"]
    assert note["fields"] == {"Front": "seul"} and "tags" not in note


def test_compact_records_have_ids_and_fields_only(col):
    n = add_basic(col, "chat", "cat", deck="Fr", tags=["animal"])
    view = FieldView(compact=True)
    res = Store(col).search_cards("chat", limit=5, view=view)
    assert "decks" not in res
    assert res["cards"] == [
        {"card_id": n.card_ids()[0], "fields": {"Front": "chat", "Back": "cat"}}
    ]
    assert Store(col).search_notes("chat", limit=5, view=view)["notes"] == [
        {"note_id": n.id, "fields": {"Front": "chat", "Back": "cat"}}
    ]
    (q,) = Store(col).todays_queue("Fr", limit=5, view=view)["cards"]
    assert set(q) == {"card_id", "fields", "queue"}


@pytest.mark.parametrize("tool", ["search_cards", "search_notes", "todays_queue"])
def test_response_budget_stops_page_and_sets_next_offset(col, tool):
    for i in range(10):
        add_basic(col, f"w{i}", "x" * 400, deck="Fr")
    s = Store(col)
    view = FieldView(max_response_chars=2000)
    args = ("Fr",) if tool == "todays_queue" else ("deck:Fr",)
    page = getattr(s, tool)(*args, limit=10, view=view)
    items = page["cards"] if tool != "search_notes" else page["notes"]
    assert 1 <= len(items) < 10
    assert page["returned"] == len(items)
    assert page["truncated"] is True and page["next_offset"] == len(items)
    assert len(json.dumps(page, ensure_ascii=False, separators=(",", ":"))) <= 2000
    # Following next_offset eventually yields everything, each page within budget.
    seen, offset = [], 0
    while offset is not None:
        p = getattr(s, tool)(*args, limit=10, offset=offset, view=view)
        seen += [c.get("card_id", c.get("note_id")) for c in p.get("cards", p.get("notes"))]
        offset = p["next_offset"]
    assert len(seen) == 10 == len(set(seen))


def test_budget_never_returns_an_empty_page(col):
    add_basic(col, "big", "y" * 5000)
    page = Store(col).search_cards("big", limit=5, view=FieldView(max_response_chars=1))
    assert page["returned"] == 1 and page["truncated"] is False


def test_search_results_are_in_id_order(col):
    notes = [add_basic(col, f"o{i}") for i in range(5)]
    s = Store(col)
    cards = s.search_cards("deck:Default", limit=10)["cards"]
    assert [c["card_id"] for c in cards] == sorted(c["card_id"] for c in cards)
    assert [n["note_id"] for n in s.search_notes("deck:Default", limit=10)["notes"]] == [
        n.id for n in notes
    ]


def test_budget_counts_deck_table_and_wrapper(col):
    for i in range(40):
        add_basic(col, f"d{i}", deck=f"Top::{'long sub deck name ' * 4}{i}")
    s = Store(col)
    view = FieldView(max_response_chars=3000)
    page = s.search_cards("deck:Top*", limit=1000, view=view)
    wrapped = {"result": page, "sync": "failed: " + "x" * 330}
    assert 1 <= page["returned"] < 40
    assert len(json.dumps(wrapped, ensure_ascii=False, separators=(",", ":"))) <= 3000
    assert set(page["decks"]) == {c["deck_id"] for c in page["cards"]}  # only decks on the page
    q = s.todays_queue("Top", limit=1000, view=view)
    assert (
        len(json.dumps({"result": q, "sync": ""}, ensure_ascii=False, separators=(",", ":")))
        <= 3000
    )


def test_unsynced_changes_clean_box_is_empty(col):
    add_basic(col, "x")  # usn -1 in a never-synced collection, but not dirty
    res = Store(col).unsynced_changes(None, 10)
    assert (
        res["counts"]
        == {
            "notes": 0,
            "decks": 0,
            "note_types": 0,
            "deleted_notes": 0,
            "moved_cards": 0,
        }
        and res["notes"] == []
    )
    assert res["confirm_token"] == Store(col).unsynced_token(None)


def test_unsynced_changes_kinds_token_and_paging(col):
    old = add_basic(col, "before", "b", deck="Fr", tags=["t"])
    time.sleep(0.01)
    since = time.time() + 1  # +1: _kind allows a second of slack, keep `old` clearly before
    time.sleep(1.05)
    col.decks.id("Fr::New")
    new = add_basic(col, "after", deck="Fr::New")
    s = Store(col)
    res = s.unsynced_changes(since, 10, view=FieldView(fields=["Front"]))
    assert res["counts"] == {
        "notes": 2,
        "decks": 2,
        "note_types": 0,
        "deleted_notes": 0,
        "moved_cards": 0,
    }  # Fr and Fr::New; Default ships synced
    by_id = {n["note_id"]: n for n in res["notes"]}
    assert by_id[old.id]["kind"] == "edited" and by_id[old.id]["fields"] == {"Front": "before"}
    assert by_id[old.id]["deck"] == "Fr" and by_id[old.id]["tags"] == ["t"]
    assert by_id[new.id]["kind"] == "added" and by_id[new.id]["deck"] == "Fr::New"
    kinds = {d["name"]: d["kind"] for d in res["decks"]}
    assert kinds["Fr::New"] == "added" and kinds["Fr"] == "changed"
    token = res["confirm_token"]
    assert len(token) == 12 and s.unsynced_token(since) == token
    page = s.unsynced_changes(since, 1)
    assert page["returned"] == 1 and page["next_offset"] == 1 and page["confirm_token"] == token
    col.decks.id("Fr::Other")
    assert s.unsynced_token(since) != token  # any write moves the token
    t2 = s.unsynced_token(since)
    new["Back"] = "edited within the same second"
    col.update_note(new)
    assert s.unsynced_token(since) != t2  # content counts, not only mod (1s resolution)


def test_unsynced_changes_lists_journal_and_token_covers_it(col, tmp_path):
    """Deletions and moves are known only from the Syncer's journal."""
    syncer = Syncer(tmp_path / "state", "k", None)
    syncer.mark_dirty()
    store = Store(col)
    since = syncer.dirty_since()
    t0 = store.unsynced_token(since, syncer.journal())
    syncer.record(
        [
            {"kind": "deleted_note", "note_id": 1, "first_field": "old"},
            {"kind": "moved_card", "card_id": 2, "from": "A", "to": "B"},
        ]
    )
    res = store.unsynced_changes(since, 10, journal=syncer.journal())
    assert res["counts"]["deleted_notes"] == 1 and res["counts"]["moved_cards"] == 1
    assert res["deleted_notes"][0]["first_field"] == "old"
    assert res["confirm_token"] != t0


# -- field filters, mod/hash -------------------------------------------------


def test_search_notes_field_info(col):
    n = add_basic(col, "chat", '<img src="cat.png"> [sound:miaou.mp3]')
    res = Store(col).search_notes("chat", limit=10, field_info=True)
    (rec,) = res["notes"]
    assert rec["fields"]["Front"] == {
        "length": 4,
        "hash": rec["fields"]["Front"]["hash"],
        "has_html": False,
    }
    back = rec["fields"]["Back"]
    assert back["has_html"] is True and back["length"] == len(n["Back"])
    assert sorted(back["media"]) == ["cat.png", "miaou.mp3"]


def test_note_hash_changes_with_content_not_with_reads(col):
    n = add_basic(col, "chat", "cat")
    s = Store(col)
    first = s.search_notes("chat", limit=1)["notes"][0]["hash"]
    assert s.search_notes("chat", limit=1)["notes"][0]["hash"] == first
    n["Back"] = "cat!"
    col.update_note(n)
    assert s.search_notes("chat", limit=1)["notes"][0]["hash"] != first


def test_search_notes_since_mod(col):
    add_basic(col, "old")
    cutoff = int(time.time()) + 1
    time.sleep(1.1)
    new = add_basic(col, "new")
    s = Store(col)
    ids = [r["note_id"] for r in s.search_notes("", limit=10, since_mod=cutoff)["notes"]]
    assert ids == [new.id]
    assert s.search_notes("deck:Default", limit=10, since_mod=0)["total"] == 2


def test_card_records_name_their_template(col):
    add_basic(col, "chat")
    (card,) = Store(col).search_cards("chat", limit=1)["cards"]
    assert card["template"] == "Card 1"


# -- get_note_type ----------------------------------------------------------


def test_get_note_type(col):
    add_basic(col, "chat")
    nt = Store(col).get_note_type("Basic")
    assert nt["name"] == "Basic" and nt["kind"] == "standard"
    assert nt["fields"] == ["Front", "Back"] and nt["sort_field"] == "Front"
    assert nt["note_count"] == 1 and nt["cards_per_template"] == {"Card 1": 1}
    (t,) = nt["templates"]
    assert t["name"] == "Card 1" and t["front"] == "{{Front}}" and "{{Back}}" in t["back"]
    assert ".card" in nt["css"]
    assert nt["contains_script"] is False and "truncated" not in nt
    assert Store(col).get_note_type(str(nt["id"]))["name"] == "Basic"


def test_get_note_type_include_flags_script_and_truncates(col):
    m = col.models.by_name("Basic")
    m["css"] += "/*" + "x" * 5000 + "*/"
    m["tmpls"][0]["afmt"] += "<script>reveal()</script>"
    col.models.update_dict(m)
    s = Store(col)
    only_css = s.get_note_type("Basic", include=["css"])
    assert "templates" not in only_css and "css" in only_css
    assert only_css["contains_script"] is True
    small = s.get_note_type("Basic", max_response_chars=2000)
    assert small["truncated"] == ["css"] and "…[+" in small["css"]
    assert small["templates"][0]["front"] == "{{Front}}"  # short values stay whole
    assert len(json.dumps(small)) < 2000


def test_get_note_type_errors(col):
    with pytest.raises(UserError, match="Unknown note type"):
        Store(col).get_note_type("Nope")
    with pytest.raises(UserError, match="include takes"):
        Store(col).get_note_type("Basic", include=["fonts"])


# -- render_card ------------------------------------------------------------


def test_render_card_by_card_id_strips_sounds(col):
    n = add_basic(col, "chat [sound:miaou.mp3]", "cat")
    r = Store(col).render_card(card_id=n.card_ids()[0])
    assert r["card_id"] == n.card_ids()[0] and r["note_id"] == n.id
    assert r["template"] == "Card 1" and r["body_class"] == "card card1"
    assert r["question"].strip() == "chat"
    assert r["answer"].endswith("cat") and "<hr id=answer>" in r["answer"]
    assert r["question_av"] == ["miaou.mp3"]
    assert ".card" in r["css"] and r["contains_script"] is False


def test_render_card_note_template_and_missing_card(col):
    m = col.models.by_name("Basic (optional reversed card)")
    note = col.new_note(m)
    note["Front"], note["Back"] = "chat", "cat"
    col.add_note(note, 1)
    s = Store(col)
    r = s.render_card(note_id=note.id, template="Card 2", side="question", body_classes="mobile")
    assert r["card_exists"] is False and "card_id" not in r
    assert r["body_class"] == "card card2 mobile" and "answer" not in r
    with pytest.raises(UserError, match="Unknown template"):
        s.render_card(note_id=note.id, template="Card 9")


def test_render_card_unsaved_note_and_cloze(col):
    s = Store(col)
    r = s.render_card(note_type="Basic", fields={"Front": "lune", "Back": "moon"})
    assert r["card_exists"] is False and "note_id" not in r
    assert r["question"] == "lune"
    r = s.render_card(
        note_type="Cloze", fields={"Text": "{{c1::Paris}} in {{c2::France}}"}, cloze=2
    )
    assert r["template"].endswith("c2") and "[...]" in r["question"] and "Paris" in r["question"]
    assert col.note_count() == 0  # nothing was saved
    with pytest.raises(UserError, match="cloze"):
        s.render_card(note_type="Cloze", fields={"Text": "{{c1::x}}"}, template="Cloze")


def test_render_card_argument_errors(col):
    s = Store(col)
    with pytest.raises(UserError, match="exactly one"):
        s.render_card()
    with pytest.raises(UserError, match="exactly one"):
        s.render_card(card_id=1, note_id=2)
    with pytest.raises(UserError, match="Unknown card"):
        s.render_card(card_id=123)
    with pytest.raises(UserError, match="Unknown field"):
        s.render_card(note_type="Basic", fields={"Nope": "x"})
    with pytest.raises(UserError, match="side"):
        s.render_card(note_type="Basic", fields={"Front": "x"}, side="back")


# -- review follow-ups --------------------------------------------------------


def _tool_json_len(result: dict) -> int:
    # What tools._call sends: the service wrapper with a long sync status line.
    wrapped = {"result": result, "sync": "x" * 330}
    return len(json.dumps(wrapped, ensure_ascii=False, separators=(",", ":")))


def test_response_budget_counts_json_escapes(col):
    m = col.models.by_name("Basic")
    m["css"] = '.a::before { content: "\\"q\\"" }\n' * 800  # quotes, backslashes, newlines
    m["tmpls"][0]["qfmt"] = '<div class="x" data-a="1">{{Front}}</div>\n' * 300
    col.models.update_dict(m)
    add_basic(col, "chat")
    s = Store(col)
    for limit in (2_000, 10_000, 50_000):
        assert _tool_json_len(s.get_note_type("Basic", max_response_chars=limit)) <= limit
        card_id = col.find_cards("chat")[0]
        assert _tool_json_len(s.render_card(card_id=card_id, max_response_chars=limit)) <= limit


def test_cloze_counts_and_labels(col):
    m = col.models.by_name("Cloze")
    note = col.new_note(m)
    note["Text"] = "{{c1::a}} {{c2::b}} {{c3::c}}"
    col.add_note(note, 1)
    s = Store(col)
    assert s.get_note_type("Cloze")["cards_per_template"] == {"Cloze": 3}
    labels = [c["template"] for c in s.search_cards("note:Cloze", limit=10)["cards"]]
    assert sorted(labels) == ["Cloze c1", "Cloze c2", "Cloze c3"]


def test_get_note_type_metadata_only(col):
    nt = Store(col).get_note_type("Basic", include=[])
    assert "templates" not in nt and "css" not in nt and nt["fields"] == ["Front", "Back"]


def test_render_card_rejects_ignored_arguments(col):
    n = add_basic(col, "chat")
    s = Store(col)
    with pytest.raises(UserError, match="fields only applies"):
        s.render_card(note_id=n.id, fields={"Front": "edited"})
    with pytest.raises(UserError, match="card_id already names"):
        s.render_card(card_id=n.card_ids()[0], template="Card 1")
    with pytest.raises(UserError, match="cloze number"):
        s.render_card(note_type="Cloze", fields={"Text": "{{c1::x}}"}, cloze=0)


def test_search_notes_argument_checks(col):
    s = Store(col)
    with pytest.raises(UserError, match="milliseconds"):
        s.search_notes("", limit=1, since_mod=int(time.time() * 1000))
    with pytest.raises(UserError, match="field_head"):
        s.search_notes("", limit=1, view=FieldView(head=0))


def test_field_info_honours_field_selection(col):
    add_basic(col, "chat", "cat")
    s = Store(col)
    (rec,) = s.search_notes("chat", limit=1, view=FieldView(fields=["Back"]), field_info=True)[
        "notes"
    ]
    assert list(rec["fields"]) == ["Back"]
    (rec,) = s.search_notes(
        "chat", limit=1, view=FieldView(exclude_fields=["Back"]), field_info=True
    )["notes"]
    assert list(rec["fields"]) == ["Front"]


def test_render_card_matches_anki(col):
    n = add_basic(col, "chat", "cat")
    card = col.get_card(n.card_ids()[0])
    r = Store(col).render_card(card_id=card.id)
    out = card.render_output(reload=True)
    assert r["question"] == out.question_text and r["answer"] == out.answer_text
    note = col.new_note(col.models.by_name("Cloze"))
    note["Text"] = "{{c1::Paris}} {{c2::France}}"
    col.add_note(note, 1)
    c2 = next(c for c in note.cards() if c.ord == 1)
    r = Store(col).render_card(note_id=note.id, cloze=2)
    assert r["card_id"] == c2.id and r["question"] == c2.render_output(reload=True).question_text


def test_new_read_tools_change_nothing(col):
    n = add_basic(col, "chat [sound:a.mp3]", '<img src="x.png">')
    before = (col.mod, col.get_note(n.id).mod, col.card_count(), col.undo_status().undo)
    s = Store(col)
    s.get_note_type("Basic")
    s.render_card(card_id=n.card_ids()[0])
    s.render_card(note_id=n.id)
    s.render_card(note_type="Cloze", fields={"Text": "{{c1::x}}"})
    s.search_notes("", limit=10, field_info=True, since_mod=0)
    s.search_notes("", limit=10, view=FieldView(head=3, tail=3))
    s.search_cards("", limit=10)
    after = (col.mod, col.get_note(n.id).mod, col.card_count(), col.undo_status().undo)
    assert after == before and col.note_count() == 1
