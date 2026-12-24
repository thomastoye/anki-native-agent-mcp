from anki_native_agent_mcp.render import FieldView, render_fields, strip_html

WIKTIONARY = (
    "<style>.x{color:red}</style><div style='a'><h3>Conjugation</h3>"
    "<audio src='a.mp3'></audio>[sound:etre.mp3]<table>"
    + "<tr><td>je suis</td><td>tu es</td></tr>" * 400
    + "</table><script>alert(1)</script></div>"
)


def test_strip_html_removes_markup_media_and_collapses_space():
    s = (
        "<style>p{}</style><div>le <b>chat</b> &amp; [sound:chat.mp3]<br>\n\n "
        "<table><tr><td>je suis</td><td>tu es</td></tr></table><script>x()</script></div>"
    )
    assert strip_html(s) == "le chat & [sound] je suis tu es"


def test_short_fields_kept_whole_and_big_field_cut_with_marker():
    fields = {
        "Word": "<b>être</b>",
        "Basic meanings of word": "v. to be",
        "Wiktionary entry": WIKTIONARY,
    }
    out, cut = render_fields(fields, FieldView(max_card_chars=300))
    assert out["Word"] == "être" and out["Basic meanings of word"] == "v. to be"
    assert cut == ["Wiktionary entry"]
    body, marker = out["Wiktionary entry"].rsplit("…[+", 1)
    assert len(body) + len("être") + len("v. to be") <= 300
    assert marker.endswith(" chars]")


def test_budget_shared_fairly_between_two_big_fields():
    out, cut = render_fields(
        {"A": "a" * 5000, "B": "b" * 5000, "C": "c"}, FieldView(max_card_chars=1001)
    )
    assert out["C"] == "c"
    assert out["A"].startswith("a" * 500) and out["B"].startswith("b" * 500)
    assert sorted(cut) == ["A", "B"]


def test_field_selection_and_exclusion_ignore_unknown_names():
    fields = {"Word": "x", "Meaning": "y", "Wiktionary entry": "z"}
    out, _ = render_fields(fields, FieldView(fields=["Word", "Nope"]))
    assert out == {"Word": "x"}
    out, _ = render_fields(fields, FieldView(exclude_fields=["Wiktionary entry", "Nope"]))
    assert out == {"Word": "x", "Meaning": "y"}


def test_raw_html_when_strip_disabled():
    out, cut = render_fields({"F": "<b>x</b>"}, FieldView(strip_html=False))
    assert out == {"F": "<b>x</b>"} and cut == []


def test_empty_rendered_fields_are_dropped_unless_requested():
    out, cut = render_fields({"A": "x", "B": "", "C": "<br>"}, FieldView())
    assert out == {"A": "x"} and cut == []
    out, _ = render_fields({"A": "x", "B": "", "C": "<br>"}, FieldView(fields=["A", "B"]))
    assert out == {"A": "x", "B": ""}


def test_media_only_fields_are_not_empty():
    fields = {"Picture": '<img src="x.png">', "Audio": "[sound:a.mp3]", "Back": ""}
    out, _ = render_fields(fields, FieldView())
    assert out == {"Picture": "[img]", "Audio": "[sound]"}


def test_head_and_tail_keep_the_ends_and_mark_the_cut():
    from anki_native_agent_mcp.render import FieldView, render_fields

    fields = {"Map": "<svg>" + "x" * 100 + "</svg>", "Word": "chat"}
    out, cut = render_fields(fields, FieldView(strip_html=False, head=5, tail=6))
    assert out["Map"] == "<svg>…[+100 chars]…</svg>"
    assert out["Word"] == "chat"
    assert cut == ["Map"]
    out, _ = render_fields(fields, FieldView(strip_html=False, head=5))
    assert out["Map"] == "<svg>…[+106 chars]"


def test_contains_script():
    from anki_native_agent_mcp.render import contains_script

    assert contains_script("<div>{{Front}}</div>", "<SCRIPT>alert(1)</script>")
    assert contains_script('<img src=x onerror="f()">')
    assert contains_script('<a href="javascript:f()">')
    # CSS is checked as the content of a <style> element (note type CSS is).
    assert contains_script("<style>.x { background: url('javascript:f()') }</style>")
    assert not contains_script(".card { color: red }", "{{Front}}<hr id=answer>{{Back}}")
    # Plain text that merely looks like an attribute or a URL scheme.
    assert not contains_script("one = 1, only = y", "see javascript: the good parts")


def test_contains_script_more_forms():
    from anki_native_agent_mcp.render import contains_script

    assert contains_script("<img/src/onerror=alert(1)>")
    # An unquoted value runs to the next space: browsers see src="x/onerror=…".
    assert not contains_script("<img/src=x/onerror=alert(1)>")
    assert contains_script("<a href='jav&#x09;ascript:f()'>x</a>")
    assert contains_script("<iframe src='data:text/html,<b>x</b>'></iframe>")
    assert not contains_script("Learn javascript: a primer")
