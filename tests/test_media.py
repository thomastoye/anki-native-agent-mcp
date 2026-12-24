import base64

import pytest

from anki_native_agent_mcp import media
from anki_native_agent_mcp.errors import UserError
from anki_native_agent_mcp.media import MediaFile
from anki_native_agent_mcp.store import Store
from tests.conftest import add_basic

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _store(col, *files, allow_script=False):
    return media.store(col, list(files), allow_script)


def test_store_text_and_binary(col):
    res = _store(
        col,
        MediaFile(filename="_arrow.svg", text="<svg><path d='M0 0'/></svg>"),
        MediaFile(filename="dot.png", data_base64=base64.b64encode(PNG).decode()),
    )
    assert [r["status"] for r in res] == ["created", "created"]
    assert col.media.have("_arrow.svg") and col.media.have("dot.png")
    assert res[1]["bytes"] == len(PNG)


def test_same_bytes_is_unchanged_different_bytes_refused(col):
    _store(col, MediaFile(filename="a.txt", text="one"))
    assert _store(col, MediaFile(filename="a.txt", text="one"))[0]["status"] == "unchanged"
    res = _store(col, MediaFile(filename="a.txt", text="two"))[0]
    assert "never overwritten" in res["error"]
    with open(f"{col.media.dir()}/a.txt") as fh:
        assert fh.read() == "one"
    assert not [n for n in __import__("os").listdir(col.media.dir()) if n.startswith("a-")]


@pytest.mark.parametrize(
    "name",
    [
        "../x.png",
        "a/b.png",
        ".hidden.png",
        "noext",
        "sp ace.png",
        "-x.png",
        "x" * 130 + ".png",
        "Upper.png",
        "a.png\n",
        "con.txt",
        "nul.svg",
        "lpt1.png",
    ],
)
def test_bad_names_refused(col, name):
    res = _store(col, MediaFile(filename=name, text="x"))[0]
    assert "not allowed" in res["error"]


def test_one_bad_file_does_not_stop_the_others(col):
    res = _store(
        col, MediaFile(filename="bad name.txt", text="x"), MediaFile(filename="ok.txt", text="y")
    )
    assert "error" in res[0] and res[1]["status"] == "created"


def test_exactly_one_payload_and_valid_base64(col):
    assert "exactly one" in _store(col, MediaFile(filename="a.txt"))[0]["error"]
    both = MediaFile(filename="a.txt", text="x", data_base64="eA==")
    assert "exactly one" in _store(col, both)[0]["error"]
    bad = MediaFile(filename="a.png", data_base64="not base64!")
    assert "base64" in _store(col, bad)[0]["error"]


def test_script_refused_unless_allowed(col):
    svg = "<svg><script>alert(1)</script></svg>"
    for f in [
        MediaFile(filename="x.svg", text=svg),
        MediaFile(filename="x.js", text="console.log(1)"),
        MediaFile(filename="y.svg", text="<svg onload='x()'/>"),
        MediaFile(filename="x.mjs", text="export {}"),
        MediaFile(filename="f.svg", text="<svg><foreignObject><div/></foreignObject></svg>"),
        MediaFile(filename="i.html", text='<iframe src="data:image/svg+xml;base64,AAA">'),
    ]:
        assert "JavaScript" in _store(col, f)[0]["error"]
    assert _store(col, MediaFile(filename="x.svg", text=svg), allow_script=True)[0]["status"] == (
        "created"
    )


def test_size_limits(col, monkeypatch):
    monkeypatch.setattr(media, "MAX_FILE_BYTES", 10)
    assert "at most 10" in _store(col, MediaFile(filename="a.txt", text="x" * 11))[0]["error"]
    monkeypatch.setattr(media, "MAX_CALL_BYTES", 15)
    res = _store(
        col, MediaFile(filename="b.txt", text="x" * 10), MediaFile(filename="c.txt", text="y" * 10)
    )
    assert res[0]["status"] == "created" and "split" in res[1]["error"]
    with pytest.raises(UserError):
        _store(col, *[MediaFile(filename=f"f{i}.txt", text="x") for i in range(21)])
    with pytest.raises(UserError):
        _store(col)


def test_extra_keys_rejected():
    with pytest.raises(ValueError):
        MediaFile(filename="a.txt", text="x", name="b")


def test_list_pattern_and_paging(col):
    for n in ["_b.svg", "_a.svg", "c.png"]:
        _store(col, MediaFile(filename=n, text="x"))
    out = media.list_files(col, "_*", 1, 0)
    assert out["total"] == 2 and [f["filename"] for f in out["files"]] == ["_a.svg"]
    assert out["next_offset"] == 1
    out = media.list_files(col, "_*", 1, 1)
    assert [f["filename"] for f in out["files"]] == ["_b.svg"] and out["next_offset"] is None
    assert media.list_files(col, "*", 100, 0)["total"] == 3


def test_get_text_image_and_usage(col):
    _store(
        col,
        MediaFile(filename="note.svg", text="<svg>" + "x" * 500 + "</svg>"),
        MediaFile(filename="dot.png", data_base64=base64.b64encode(PNG).decode()),
        MediaFile(filename="s.mp3", data_base64=base64.b64encode(b"ID3").decode()),
    )
    add_basic(col, "front", '<img src="dot.png">')
    s = Store(col)
    svg = media.get(s, "note.svg", 100)
    assert svg["truncated"] and svg["text"].startswith("<svg>") and not svg["contains_script"]
    assert svg["used_by_notes"] == 0 and "unused_warning" in svg
    img = media.get(s, "dot.png", 100)
    assert img["_image"] == (PNG, "png") and img["used_by_notes"] == 1
    assert "unused_warning" not in img
    assert "metadata" in media.get(s, "s.mp3", 100)["note"]


@pytest.mark.parametrize("name", ["../collection.anki2", "missing.png", "", ".x"])
def test_get_refuses_unknown_and_outside_names(col, name):
    with pytest.raises(UserError):
        media.get(Store(col), name, 100)


def test_text_must_be_utf8(col):
    utf16 = "<svg><script>alert(1)</script></svg>".encode("utf-16")
    f = MediaFile(filename="u.svg", data_base64=base64.b64encode(utf16).decode())
    assert "UTF-8" in _store(col, f)[0]["error"]
    assert not col.media.have("u.svg")


def test_raster_data_urls_in_svg_are_fine(col):
    svg = '<svg><image href="data:image/png;base64,AAAA"/></svg>'
    assert _store(col, MediaFile(filename="ok.svg", text=svg))[0]["status"] == "created"


def test_renamed_by_anki_is_removed(col, monkeypatch):
    real = col.media.write_data

    def write(name, data):
        real("renamed.txt", data)
        return "renamed.txt"

    monkeypatch.setattr(col.media, "write_data", write)
    res = _store(col, MediaFile(filename="a.txt", text="x"))[0]
    assert "nothing was stored" in res["error"]
    assert "renamed.txt" not in __import__("os").listdir(col.media.dir())


def test_used_by_counts_references_not_substrings(col):
    _store(col, MediaFile(filename="a.png", data_base64=base64.b64encode(PNG).decode()))
    add_basic(col, "front", '<img src="banana.png">')
    add_basic(col, "mention", "see a.png")
    out = media.get(Store(col), "a.png", 100)
    assert out["used_by_notes"] == 0 and "unused_warning" in out


@pytest.mark.parametrize(
    "text",
    [
        '<?xml version="1.0" encoding="ISO-2022-JP"?><svg><scr\x1b(Bipt></svg>',
        '<html><meta charset="iso-2022-jp"><p>x</p></html>',
        "<svg>\x1b</svg>",
    ],
)
def test_other_encodings_and_control_chars_refused(col, text):
    ext = "html" if "<html" in text else "svg"
    assert "UTF-8" in _store(col, MediaFile(filename=f"e.{ext}", text=text))[0]["error"]


def test_utf8_declaration_and_data_words_are_fine(col):
    svg = '<?xml version="1.0" encoding="UTF-8"?><svg><rect title="schema data:x"/></svg>'
    assert _store(col, MediaFile(filename="d.svg", text=svg))[0]["status"] == "created"
    enc = '<svg><use href="&#100;ata:image/svg+xml,x"/></svg>'
    assert "JavaScript" in _store(col, MediaFile(filename="e.svg", text=enc))[0]["error"]
