"""Edits across many notes: explicit per-note edits, and literal find/replace.

Both sync normally (no schema change). find_replace runs the same Python code
for its preview and its real call, so the change applied is the change
previewed, and its confirm_token pins the exact new values.
"""

import re

from anki.errors import NotFoundError
from anki.notes import Note, NoteFieldsCheckResult
from pydantic import BaseModel, ConfigDict

from .errors import UserError
from .store import (
    MAX_FIELD_CHARS,
    Store,
    note_hash,
    refuse_new_card_script,
    refuse_new_field_script,
)
from .tokens import digest

MAX_EDITS = 100
MAX_EDIT_CHARS = 500_000
MAX_REPLACE_NOTES = 1000
MAX_FIND_REPLACE_CHARS = 10_000
MAX_REPLACE_GROWTH = 5_000_000
SAMPLES = 5
CONTEXT = 60
SNIPPET_CHARS = 400
_CLOZE = re.compile(r"\{\{c\d+::|c\d+::")
_MARKUP = re.compile(r"<[^<>]*>|&[#\w]+;")


class NoteEdit(BaseModel):
    # A misspelt key (e.g. `tags` for add_tags, or `hash` for expected_hash)
    # must fail loudly, not silently do nothing or drop the conflict check.
    model_config = ConfigDict(extra="forbid")

    note_id: int
    fields: dict[str, str] | None = None
    add_tags: list[str] | None = None
    remove_tags: list[str] | None = None
    expected_hash: str | None = None


def update_notes(store: Store, edits: list[NoteEdit], allow_script: bool = False) -> list[dict]:
    if len(edits) > MAX_EDITS:
        raise UserError(f"At most {MAX_EDITS} notes per call; got {len(edits)}.")
    size = sum(len(v) for e in edits for v in (e.fields or {}).values())
    if size > MAX_EDIT_CHARS:
        raise UserError(
            f"At most {MAX_EDIT_CHARS} characters of field content per call; got {size}. "
            "Split the edits, or use find_replace for repeated changes."
        )
    if len({e.note_id for e in edits}) != len(edits):
        raise UserError("Each note_id may appear only once per call.")
    col = store.col
    results: list[dict] = []
    changed: list[Note] = []
    for i, e in enumerate(edits):
        res = {"index": i, "note_id": e.note_id}
        try:
            note = col.get_note(e.note_id)
        except NotFoundError:
            results.append(res | {"status": "not_found"})
            continue
        if e.expected_hash is not None and e.expected_hash != note_hash(note):
            results.append(
                res
                | {
                    "status": "conflict",
                    "hash": note_hash(note),
                    "error": "The note changed since it was read; read it again.",
                }
            )
            continue
        before = note_hash(note)
        try:
            store.set_fields(note, e.fields or {}, allow_script)
        except UserError as err:
            results.append(res | {"status": "invalid_field", "error": str(err)})
            continue
        for tag in e.add_tags or []:
            note.add_tag(tag)
        for tag in e.remove_tags or []:
            note.remove_tag(tag)
        if note.fields_check() == NoteFieldsCheckResult.EMPTY:
            results.append(res | {"status": "invalid_field", "error": "The first field is empty."})
            continue
        if not allow_script:
            try:
                refuse_new_card_script(col, note, col.get_note(note.id))
            except UserError as err:
                results.append(res | {"status": "invalid_field", "error": str(err)})
                continue
        if note_hash(note) == before:
            results.append(res | {"status": "unchanged", "hash": before})
            continue
        changed.append(note)
        results.append(res | {"status": "updated", "_before": before})
    if changed:
        # One backend call, one transaction for every valid edit.
        col.update_notes(changed)
    # Anki normalises on save (Unicode NFC, tag case and spaces, empty tags):
    # report the status and hash of what was stored, so the hash can be passed
    # back as expected_hash.
    for r in results:
        before = r.pop("_before", None)
        if before is not None:
            stored = note_hash(col.get_note(r["note_id"]))
            r["hash"] = stored
            if stored == before:
                r["status"] = "unchanged"
    return results


class _Replacement:
    def __init__(self, find: str, replace: str, match_case: bool):
        if not find:
            raise UserError("find must not be empty.")
        if len(find) > MAX_FIND_REPLACE_CHARS or len(replace) > MAX_FIND_REPLACE_CHARS:
            raise UserError(f"find and replace are limited to {MAX_FIND_REPLACE_CHARS} chars.")
        flags = 0 if match_case else re.IGNORECASE
        # Literal text only: re.escape means no pattern syntax and no
        # catastrophic backtracking; the function replacement means no
        # backreference syntax in `replace`.
        self.pattern = re.compile(re.escape(find), flags)
        self.replace = replace

    def apply(self, value: str) -> tuple[str, int]:
        return self.pattern.subn(lambda _m: self.replace, value)


def _plan(store: Store, query, find, replace, fields, match_case, allow_script=False) -> dict:
    if not (query or "").strip():
        raise UserError(
            'query must not be empty: name the notes to change (e.g. deck:"X" or '
            'note:"Type"). To change every note, say so explicitly with a query.'
        )
    rep = _Replacement(find, replace, match_case)
    if fields is not None:
        if not fields:
            raise UserError("fields is empty; leave it out to search every field.")
        fields = list(dict.fromkeys(fields))
    col = store.col
    nids = store.find_ids(col.find_notes, query, "n.id asc")
    changes = []  # (note, {field: new_value}, count)
    total = growth = over_cap = 0
    seen_fields: set[str] = set()
    for nid in nids:
        note = col.get_note(nid)
        names = note.keys()
        seen_fields.update(names)
        wanted = [n for n in (fields or names) if n in names]
        if len(changes) >= MAX_REPLACE_NOTES:
            # Over the cap: only count, never build the new values (memory).
            over_cap += any(
                m.group() != rep.replace for n in wanted for m in rep.pattern.finditer(note[n])
            )
            continue
        new: dict[str, str] = {}
        count = 0
        for name in wanted:
            # The size first, from the matches alone: a long replacement times
            # many matches must not be built in memory to find out.
            delta = sum(len(rep.replace) - len(m.group()) for m in rep.pattern.finditer(note[name]))
            growth += max(0, delta)
            if delta > 0 and (
                len(note[name]) + delta > MAX_FIELD_CHARS or growth > MAX_REPLACE_GROWTH
            ):
                raise UserError(
                    f"Note {note.id}: this replacement would make fields too long (at most "
                    f"{MAX_FIELD_CHARS} characters per field, {MAX_REPLACE_GROWTH} added per "
                    "call). Narrow the query or shorten the replacement."
                )
            value, n = rep.apply(note[name])
            if n and value != note[name]:
                new[name] = value
                count += n
        if new and names[0] in new and not new[names[0]].strip():
            raise UserError(
                f"Note {note.id} would get an empty first field ({names[0]}); Anki needs "
                "it. Narrow the query or change find/replace."
            )
        if new:
            changes.append((note, new, count))
            total += count
    # Over the cap, the preview reports it and the real call refuses: no
    # need to render every card first.
    if not allow_script and not over_cap:
        for note, new, _ in changes:
            try:
                refuse_new_field_script({k: (note[k], v) for k, v in new.items()})
                edited = col.get_note(note.id)
                for k, v in new.items():
                    edited[k] = v
                refuse_new_card_script(col, edited, note)
            except UserError as err:
                raise UserError(f"Note {note.id}: {err}") from err
    unknown = sorted(set(fields or ()) - seen_fields) if nids else []
    if unknown:
        raise UserError(
            f"Field(s) {unknown} exist on none of the matched notes; "
            f"their fields are {sorted(seen_fields)}."
        )
    return {
        "matched": len(nids),
        "changes": changes,
        "replacements": total,
        "over_cap": over_cap,
    }


def _token(query, find, replace, fields, match_case, changes) -> str:
    rows = [[n.id, note_hash(n), sorted(new.items())] for n, new, _ in changes]
    return digest(query, find, replace, fields, match_case, rows)


def _snippet(old: str, rep: "_Replacement") -> dict:
    """The first change in a field with CONTEXT chars around it, every match
    in that window replaced, and how many matches in the whole field sit
    inside markup (a tag, an attribute, an entity): the HTML-unaware part."""
    m = rep.pattern.search(old)
    start, end = max(0, m.start() - CONTEXT), min(len(old), m.end() + CONTEXT)
    window = old[start:end]
    after, _ = rep.apply(window)
    dots = ("…" if start else "", "…" if end < len(old) else "")
    # One pass over matches and markup spans together (both come in order).
    spans = _MARKUP.finditer(old)
    span = next(spans, None)
    in_markup = 0
    for x in rep.pattern.finditer(old):
        while span is not None and span.end() <= x.start():
            span = next(spans, None)
        if span is not None and span.start() < x.end():
            in_markup += 1
    return _drop_none(
        {
            "before": _clip(dots[0] + window + dots[1]),
            "after": _clip(dots[0] + after + dots[1]),
            "matches_in_markup": in_markup or None,
        }
    )


def _clip(text: str) -> str:
    return text if len(text) <= SNIPPET_CHARS else text[:SNIPPET_CHARS] + "…"


def _drop_none(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


def find_replace_preview(
    store: Store, query, find, replace, fields, match_case, allow_script=False
) -> dict:
    plan = _plan(store, query, find, replace, fields, match_case, allow_script)
    changes = plan["changes"]
    decks: dict[str, int] = {}
    for note, _, _ in changes:
        for name in sorted({store.col.decks.name(c.did) for c in note.cards()}):
            decks[name] = decks.get(name, 0) + 1
    rep = _Replacement(find, replace, match_case)
    samples = []
    for note, new, count in changes[:SAMPLES]:
        name = next(iter(new))
        samples.append(
            {
                "note_id": note.id,
                "field": name,
                "replacements": count,
                **_snippet(note[name], rep),
            }
        )
    out = {
        "notes_matched": plan["matched"],
        "notes_changed": len(changes) + plan["over_cap"],
        "replacements": plan["replacements"],
        "decks": decks,
        "samples": samples,
        "confirm_token": _token(query, find, replace, fields, match_case, changes),
    }
    if _CLOZE.search(find) or _CLOZE.search(replace):
        out["warning"] = (
            "This changes cloze numbers: Anki creates cards for new numbers and leaves "
            "cards of numbers that disappear blank (until Tools > Empty Cards)."
        )
    if plan["over_cap"]:
        out["error"] = (
            f"{out['notes_changed']} notes would change; at most {MAX_REPLACE_NOTES} per call. "
            "Narrow the query (e.g. by deck) and run it in parts."
        )
    return out


def find_replace_apply(
    store: Store, query, find, replace, fields, match_case, confirm_token: str, allow_script=False
) -> dict:
    plan = _plan(store, query, find, replace, fields, match_case, allow_script)
    changes = plan["changes"]
    if plan["over_cap"]:
        raise UserError(f"At most {MAX_REPLACE_NOTES} notes per call; narrow the query.")
    if confirm_token != _token(query, find, replace, fields, match_case, changes):
        raise UserError(
            "confirm_token does not match: the matching notes changed since the preview, "
            "or the arguments differ. Call find_replace with dry_run=true again."
        )
    for note, new, _ in changes:
        for name, value in new.items():
            note[name] = value
    if changes:
        store.col.update_notes([n for n, _, _ in changes])
    return {"notes_changed": len(changes), "replacements": plan["replacements"]}
