import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from anki_native_agent_mcp.errors import SyncRefused, UserError
from anki_native_agent_mcp.tools import build_mcp

TOOLS = {
    "sync",
    "unsynced_changes",
    "sync_force_pull",
    "todays_queue",
    "search_cards",
    "search_notes",
    "get_note_type",
    "render_card",
    "store_media",
    "list_media",
    "get_media",
    "list_decks",
    "list_note_types",
    "add_notes",
    "update_note",
    "create_deck",
    "create_note_type",
    "update_note_type",
    "update_notes",
    "find_replace",
    "delete_notes",
    "move_cards",
    "restructure_note_type",
    "change_note_type",
}


class StubService:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def f(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            if name == "todays_queue" and args[0] == "Nope":
                raise UserError("Unknown deck: 'Nope'")
            if name == "sync_now":
                raise SyncRefused("full upload refused")
            return {"result": {"echo": name}, "sync": "synced"}

        return f


async def test_exactly_the_planned_tools():
    names = {t.name for t in await build_mcp(StubService()).list_tools()}
    assert names == TOOLS


async def test_add_notes_passes_models():
    svc = StubService()
    r = await build_mcp(svc).call_tool(
        "add_notes",
        {"notes": [{"deck": "Fr", "note_type": "Basic", "fields": {"Front": "a"}}]},
    )
    assert json.loads(r.content[0].text)["result"] == {"echo": "add_notes"}
    name, args, _ = svc.calls[0]
    assert name == "add_notes" and args[0][0].deck == "Fr" and args[1] is False


async def test_todays_queue_defaults():
    from anki_native_agent_mcp.render import FieldView

    svc = StubService()
    await build_mcp(svc).call_tool("todays_queue", {"deck": "Fr"})
    assert svc.calls[0] == ("todays_queue", ("Fr", 50, 0, FieldView()), {})
    assert FieldView() == FieldView(None, None, True, 1000, False, 50_000)


@pytest.mark.parametrize("tool", ["todays_queue", "search_cards", "search_notes"])
async def test_read_tools_pass_paging_and_field_view(tool):
    from anki_native_agent_mcp.render import FieldView

    svc = StubService()
    first = {"todays_queue": {"deck": "Fr"}}.get(tool, {"query": "deck:Fr"})
    await build_mcp(svc).call_tool(
        tool,
        {
            **first,
            "limit": 10,
            "offset": 20,
            "exclude_fields": ["Wiktionary entry"],
            "strip_html": False,
            "max_card_chars": 300,
            "compact": True,
            "max_response_chars": 9000,
        },
    )
    _, args, _ = svc.calls[0]
    assert args[1:4] == (
        10,
        20,
        FieldView(
            exclude_fields=["Wiktionary entry"],
            strip_html=False,
            max_card_chars=300,
            compact=True,
            max_response_chars=9000,
        ),
    )


@pytest.mark.parametrize(
    "tool,args,msg",
    [("todays_queue", {"deck": "Nope"}, "Unknown deck"), ("sync", {}, "full upload refused")],
)
async def test_errors_become_tool_errors(tool, args, msg):
    with pytest.raises(ToolError, match=msg):
        await build_mcp(StubService()).call_tool(tool, args)


async def test_unsynced_changes_passes_paging_and_view():
    from anki_native_agent_mcp.render import FieldView

    svc = StubService()
    await build_mcp(svc).call_tool("unsynced_changes", {"limit": 5, "fields": ["Front"]})
    assert svc.calls[0] == ("unsynced_changes", (5, 0, FieldView(fields=["Front"])), {})


async def test_sync_force_pull_requires_and_passes_token():
    svc = StubService()
    r = await build_mcp(svc).call_tool("sync_force_pull", {"confirm_token": "abc123"})
    assert json.loads(r.content[0].text)["result"] == {"echo": "force_pull"}
    assert svc.calls[0] == ("force_pull", ("abc123",), {})
    with pytest.raises(ToolError):
        await build_mcp(StubService()).call_tool("sync_force_pull", {})


async def test_results_are_compact_utf8_json_text():
    class Svc(StubService):
        def __getattr__(self, name):
            return lambda *a, **k: {"result": {"mot": "été", "n": [1, 2]}, "sync": "synced"}

    r = await build_mcp(Svc()).call_tool("list_decks", {})
    text = r.content[0].text
    assert text == '{"result":{"mot":"été","n":[1,2]},"sync":"synced"}'
    assert r.structured_content is None


async def test_search_notes_passes_field_filters():
    from anki_native_agent_mcp.render import FieldView

    svc = StubService()
    await build_mcp(svc).call_tool(
        "search_notes",
        {"query": "x", "field_head": 40, "field_tail": 10, "field_info": True, "since_mod": 5},
    )
    _, args, _ = svc.calls[0]
    assert args[3] == FieldView(head=40, tail=10)
    assert args[4:] == (True, 5)


async def test_get_note_type_and_render_card_pass_arguments():
    svc = StubService()
    mcp = build_mcp(svc)
    await mcp.call_tool("get_note_type", {"note_type": "Basic", "include": ["css"]})
    await mcp.call_tool("render_card", {"note_id": 7, "template": "Card 2", "side": "answer"})
    assert svc.calls[0] == ("get_note_type", ("Basic", ["css"], 50_000), {})
    name, _, kwargs = svc.calls[1]
    assert name == "render_card"
    assert kwargs["note_id"] == 7 and kwargs["template"] == "Card 2" and kwargs["side"] == "answer"
    assert kwargs["card_id"] is None and kwargs["max_response_chars"] == 50_000


async def test_note_type_tools_parse_templates_and_ops():
    from anki_native_agent_mcp.notetypes import NewTemplate, SetCss, SetTemplate

    svc = StubService()
    mcp = build_mcp(svc)
    await mcp.call_tool(
        "create_note_type",
        {"name": "V", "fields": ["A"], "templates": [{"name": "T", "front": "{{A}}", "back": ""}]},
    )
    assert svc.calls[0] == (
        "create_note_type",
        (
            "V",
            ["A"],
            [NewTemplate(name="T", front="{{A}}", back="")],
            "standard",
            None,
            None,
            False,
        ),
        {},
    )
    await mcp.call_tool(
        "update_note_type",
        {
            "note_type": "V",
            "ops": [
                {"op": "set_css", "css": "a{}"},
                {"op": "set_template", "template": "T", "front": "{{A}}!"},
            ],
        },
    )
    name, args, _ = svc.calls[1]
    assert name == "update_note_type"
    assert args == (
        "V",
        [
            SetCss(op="set_css", css="a{}"),
            SetTemplate(op="set_template", template="T", front="{{A}}!"),
        ],
        True,
        None,
        False,
    )


async def test_update_note_type_rejects_structure_ops():
    with pytest.raises(ToolError):
        await build_mcp(StubService()).call_tool(
            "update_note_type", {"note_type": "V", "ops": [{"op": "add_field", "name": "X"}]}
        )


async def test_batch_tools_pass_arguments():
    from anki_native_agent_mcp.batch import NoteEdit

    svc = StubService()
    mcp = build_mcp(svc)
    await mcp.call_tool(
        "update_notes", {"notes": [{"note_id": 1, "fields": {"Back": "x"}, "expected_hash": "h"}]}
    )
    assert svc.calls[0] == (
        "update_notes",
        ([NoteEdit(note_id=1, fields={"Back": "x"}, expected_hash="h")], False),
        {},
    )
    await mcp.call_tool("find_replace", {"query": "deck:Fr", "find": "a", "replace": "b"})
    assert svc.calls[1] == (
        "find_replace",
        ("deck:Fr", "a", "b", None, True, True, None, False),
        {},
    )


async def test_get_media_returns_viewable_image():
    from mcp.types import ImageContent, TextContent

    class Svc(StubService):
        def get_media(self, filename, max_chars, include_audio=False):
            return {"result": {"filename": filename, "_image": (b"\x89PNG", "png")}, "sync": "s"}

    mcp = build_mcp(Svc())
    out = await mcp.call_tool("get_media", {"filename": "a.png"})
    blocks = out.content
    assert isinstance(blocks[0], TextContent) and "_image" not in blocks[0].text
    assert isinstance(blocks[1], ImageContent) and blocks[1].mime_type == "image/png"


async def test_store_media_parses_files():
    from anki_native_agent_mcp.media import MediaFile

    svc = StubService()
    await build_mcp(svc).call_tool(
        "store_media", {"files": [{"filename": "_a.svg", "text": "<svg/>"}]}
    )
    assert svc.calls[0] == (
        "store_media",
        ([MediaFile(filename="_a.svg", text="<svg/>")], False),
        {},
    )


async def test_every_tool_has_annotations():
    tools = {t.name: t for t in await build_mcp(StubService()).list_tools()}
    destructive = {n for n, t in tools.items() if t.annotations.destructive_hint}
    read_only = {n for n, t in tools.items() if t.annotations.read_only_hint}
    assert destructive == {
        "update_note",
        "update_notes",
        "find_replace",
        "update_note_type",
        "delete_notes",
        "move_cards",
        "sync_force_pull",
        "restructure_note_type",
        "change_note_type",
    }
    assert "get_media" in read_only and not read_only & destructive
    assert all(t.annotations is not None for t in tools.values())


async def test_get_media_returns_audio_when_asked():
    from mcp.types import AudioContent

    class Svc(StubService):
        def get_media(self, filename, max_chars, include_audio=False):
            res = {"filename": filename}
            if include_audio:
                res["_audio"] = (b"ID3", "mpeg")
            return {"result": res, "sync": "s"}

    mcp = build_mcp(Svc())
    out = await mcp.call_tool("get_media", {"filename": "a.mp3", "include_audio": True})
    assert isinstance(out.content[1], AudioContent) and out.content[1].mime_type == "audio/mpeg"
    out = await mcp.call_tool("get_media", {"filename": "a.mp3"})
    assert len(out.content) == 1


async def test_disabled_tools_are_not_offered():
    from anki_native_agent_mcp.tools import ANNOTATIONS

    mcp = build_mcp(StubService(), disabled=["delete_notes", "sync"])
    names = {t.name for t in await mcp.list_tools()}
    assert "delete_notes" not in names and "sync" not in names and "search_notes" in names
    assert "Turned off on this server by its owner: delete_notes, sync" in mcp.instructions
    mcp = build_mcp(StubService(), disabled=["destructive"])
    names = {t.name for t in await mcp.list_tools()}
    destructive = {n for n, a in ANNOTATIONS.items() if a.destructive_hint}
    assert destructive and not (names & destructive) and "add_notes" in names


def test_unknown_disabled_tool_stops_startup():
    with pytest.raises(ValueError, match="Unknown tool 'delete_note'"):
        build_mcp(StubService(), disabled=["delete_note"])
