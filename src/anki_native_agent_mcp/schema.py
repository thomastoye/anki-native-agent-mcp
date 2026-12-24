"""restructure_note_type and change_note_type: note type changes that need a
full sync, ending in a full upload that replaces AnkiWeb's collection.

Both are measured on a throwaway copy of the collection (notetypes.snapshot),
for the preview and again for the real call; the confirm token pins the note
type(s), the ops or mapping and the measured outcome. The sequence around the
real call (sync, token, backup, marker, apply, full upload, retry) lives in
AnkiService._schema_write.
"""

import copy
from collections import Counter
from typing import Annotated, Literal

from anki.collection import Collection
from anki.errors import AnkiException, NotFoundError
from pydantic import BaseModel, ConfigDict, Field

from .delete_move import card_state, first_field, was_reviewed
from .errors import UserError
from .notetypes import (
    MODEL_CLOZE,
    Rename,
    RenameField,
    RenameTemplate,
    SetCss,
    SetTemplate,
    anki_message,
    apply_edit_op,
    check_field_name,
    check_name,
    cut,
    empty_cards,
    find_template,
    refuse_template_script,
    snapshot,
)
from .render import model_css_and_templates, script_fragments
from .store import Store, note_hash
from .tokens import digest

MAX_CHANGE_NOTES = 1000
SAMPLES = 5

FULL_UPLOAD_WARNING = (
    "This replaces the whole AnkiWeb collection with the server's. Before confirming, "
    "sync every other device (phone, desktop). Afterwards each of them asks 'upload or "
    "download?' on its next sync: choose Download. Anything they had not synced is "
    "lost, and choosing Upload undoes this change. Do not review or sync on other "
    "devices until this call has returned: what reaches AnkiWeb during the upload is "
    "overwritten."
)


class _Op(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AddField(_Op):
    op: Literal["add_field"]
    name: str
    position: int | None = None


class RemoveField(_Op):
    op: Literal["remove_field"]
    field: str


class RepositionField(_Op):
    op: Literal["reposition_field"]
    field: str
    position: int


class AddTemplate(_Op):
    op: Literal["add_template"]
    name: str
    front: str
    back: str


class RemoveTemplate(_Op):
    op: Literal["remove_template"]
    template: str


class RepositionTemplate(_Op):
    op: Literal["reposition_template"]
    template: str
    position: int


class SetSortField(_Op):
    op: Literal["set_sort_field"]
    field: str


RestructureOp = Annotated[
    AddField
    | RemoveField
    | RepositionField
    | AddTemplate
    | RemoveTemplate
    | RepositionTemplate
    | SetSortField
    | SetCss
    | SetTemplate
    | RenameTemplate
    | RenameField
    | Rename,
    Field(discriminator="op"),
]
_EDIT_OPS = (SetCss, SetTemplate, RenameTemplate, RenameField, Rename)


def _hash(obj) -> str:
    return digest(obj)


def _model_content(m: dict) -> list:
    return [
        m["id"],
        m["name"],
        m["type"],
        m["css"],
        m.get("sortf", 0),
        [[f["id"], f["name"]] for f in m["flds"]],
        [[t["id"], t["name"], t["qfmt"], t["afmt"]] for t in m["tmpls"]],
    ]


def _field(m: dict, name: str) -> dict:
    for f in m["flds"]:
        if f["name"] == name:
            return f
    raise UserError(f"Unknown field {name!r}; fields: {[f['name'] for f in m['flds']]}")


def _position(pos: int, count: int, what: str) -> int:
    if not 0 <= pos < count:
        raise UserError(f"{what} position {pos} out of range 0..{count - 1}.")
    return pos


def _model_by_name(col: Collection, name: str) -> dict:
    return Store(col).find_model(name)


# -- restructure_note_type ----------------------------------------------------


def build_restructure(col: Collection, model: dict, ops: list, allow_script: bool) -> dict:
    """The note type dict after the ops (in memory; nothing saved)."""
    if not ops:
        raise UserError("No ops given.")
    mm = col.models
    m = copy.deepcopy(model)
    cloze = m["type"] == MODEL_CLOZE
    for op in ops:
        if isinstance(op, _EDIT_OPS):
            apply_edit_op(mm, m, op)
        elif isinstance(op, AddField):
            name = check_field_name(op.name)
            if name in mm.field_names(m):
                raise UserError(f"A field named {name!r} exists.")
            f = mm.new_field(name)
            mm.add_field(m, f)
            if op.position is not None:
                mm.reposition_field(m, f, _position(op.position, len(m["flds"]), "Field"))
        elif isinstance(op, RemoveField):
            f = _field(m, op.field)
            if len(m["flds"]) == 1:
                raise UserError("A note type needs at least one field.")
            mm.remove_field(m, f)
        elif isinstance(op, RepositionField):
            f = _field(m, op.field)
            mm.reposition_field(m, f, _position(op.position, len(m["flds"]), "Field"))
        elif isinstance(op, SetSortField):
            mm.set_sort_index(m, m["flds"].index(_field(m, op.field)))
        elif cloze:
            raise UserError("Cloze note types have one template; it cannot be added or removed.")
        elif isinstance(op, AddTemplate):
            name = check_name(op.name, "Template name")
            if any(t["name"] == name for t in m["tmpls"]):
                raise UserError(f"A template named {name!r} exists.")
            t = mm.new_template(name)
            t["qfmt"], t["afmt"] = op.front, op.back
            mm.add_template(m, t)
        elif isinstance(op, RemoveTemplate):
            t = find_template(m, op.template)
            if len(m["tmpls"]) == 1:
                raise UserError("A note type needs at least one template.")
            mm.remove_template(m, t)
        elif isinstance(op, RepositionTemplate):
            t = find_template(m, op.template)
            mm.reposition_template(m, t, _position(op.position, len(m["tmpls"]), "Template"))
        else:  # pragma: no cover - pydantic rejects unknown ops
            raise UserError(f"Unknown op {op!r}")
    refuse_template_script(allow_script, model_css_and_templates(m), model_css_and_templates(model))
    return m


def _script_sides(col: Collection, card_ids) -> Counter:
    """(card id, side, fragment) -> count over the rendered sides. Card ids
    are kept by both tools for cards that survive, so script is "new" exactly
    when that card side did not have it before (or the card is new)."""
    out: Counter = Counter()
    for cid in card_ids:
        r = col.get_card(cid).render_output()
        for side, text in (("question", r.question_text), ("answer", r.answer_text)):
            for frag, n in script_fragments(text).items():
                out[(cid, side, frag)] += n
    return out


def _refuse_new_script(new: set, allow_script: bool) -> None:
    if new and not allow_script:
        sides = len({k[:2] for k in new})
        raise UserError(
            f"After this change, {sides} card side(s) would contain JavaScript they did "
            f"not have before (e.g. card {min(k[0] for k in new)}). It runs on every device the "
            "person reviews on. Ask the person first; pass allow_script=true only if they agree."
        )


def _by_template(col: Collection, card_ids) -> dict[str, int]:
    out: dict[str, int] = {}
    for cid in card_ids:
        card = col.get_card(cid)
        m = col.models.get(card.note().mid)
        name = m["tmpls"][0 if m["type"] == MODEL_CLOZE else card.ord]["name"]
        out[name] = out.get(name, 0) + 1
    return out


def _loss_report(col, deleted_ids, losing_notes, allow_card_loss, allow_data_loss) -> dict:
    reviewed = [cid for cid in deleted_ids if was_reviewed(col, col.get_card(cid))]
    out: dict = {}
    if deleted_ids:
        out["cards_to_delete"] = _by_template(col, deleted_ids)
        out["reviewed_cards_to_delete"] = len(reviewed)
    if losing_notes:
        out["notes_losing_data"] = len(losing_notes)
        out["data_loss_samples"] = losing_notes[:SAMPLES]
    needs = []
    if deleted_ids and not allow_card_loss:
        needs.append(
            f"allow_card_loss ({len(deleted_ids)} cards deleted, {len(reviewed)} reviewed)"
        )
    if losing_notes and not allow_data_loss:
        needs.append(f"allow_data_loss ({len(losing_notes)} notes lose field content)")
    if needs:
        out["error"] = (
            "Refused unless the person agrees to the loss: preview again with "
            + " and ".join(needs)
            + "."
        )
    return out, reviewed


def restructure_preview(
    store: Store, name: str, ops: list, allow_script, allow_card_loss, allow_data_loss
) -> dict:
    model = store.find_model(name)
    build_restructure(store.col, model, ops, allow_script)  # validate on the real one
    with snapshot(store.col) as col:
        mid = model["id"]
        m0 = col.models.get(mid)
        before_ids = set(col.find_cards(f"mid:{mid}"))
        # Deck and scheduling of every card of the type: a card moved or
        # reviewed after the preview must invalidate the token.
        card_rows = sorted(card_state(col.get_card(c)) for c in before_ids)
        empty_before = empty_cards(col, before_ids)
        script_before = _script_sides(col, before_ids)
        m = build_restructure(col, m0, ops, allow_script)
        # By original position, as Anki itself maps them: ids can be null on
        # note types made by older Anki versions; new entries have ord None.
        kept_fields = {f["ord"] for f in m["flds"] if f.get("ord") is not None}
        removed_names = [f["name"] for f in m0["flds"] if f["ord"] not in kept_fields]
        losing = []
        for nid in col.models.nids(mid):
            note = col.get_note(nid)
            if any(note[n].strip() for n in removed_names):
                losing.append(
                    {"note_id": nid, "first_field": first_field(note), "_h": note_hash(note)}
                )
        kept_tmpls = {t["ord"] for t in m["tmpls"] if t.get("ord") is not None}
        cloze = m0["type"] == MODEL_CLOZE
        deleted_by_tmpl = sorted(
            cid for cid in before_ids if not cloze and col.get_card(cid).ord not in kept_tmpls
        )
        loss, reviewed = _loss_report(
            col, deleted_by_tmpl, losing, allow_card_loss, allow_data_loss
        )
        try:
            col.models.update_dict(m)
        except AnkiException as e:
            raise UserError(f"Anki refused the change: {anki_message(e)}") from e
        if not col.schema_changed():
            raise UserError(
                "None of these ops changes the note type's structure, so no full upload is "
                "needed: use update_note_type (normal sync) instead."
            )
        after_ids = set(col.find_cards(f"mid:{mid}"))
        deleted = sorted(before_ids - after_ids)
        if set(deleted) - set(deleted_by_tmpl):
            raise UserError(
                f"Anki would delete {len(set(deleted) - set(deleted_by_tmpl))} card(s) this "
                "preview did not predict; refusing. Split the ops into smaller calls."
            )
        created = after_ids - before_ids
        created_by = _by_template(col, created)
        blank = empty_cards(col, before_ids & after_ids) - empty_before
        _refuse_new_script(_script_sides(col, after_ids) - script_before, allow_script)
        sample = None
        nids = col.models.nids(mid)
        if nids:
            note = col.get_note(nids[0])
            sample = {
                "note_id": note.id,
                "fields": {k: cut(v) for k, v in note.items()},
                "cards": {
                    t["name"]: cut(note.ephemeral_card(i).render_output().question_text)
                    for i, t in enumerate(m["tmpls"][:3])
                },
            }
        after_model = col.models.get(mid)
    note_count = len(store.col.models.nids(model["id"]))
    out = {
        "note_type": model["name"],
        "ops": [op.model_dump() for op in ops],
        "note_count": note_count,
        "fields_after": [f["name"] for f in after_model["flds"]],
        "templates_after": [t["name"] for t in after_model["tmpls"]],
        "cards_to_create": created_by,
        **loss,
        "warning": FULL_UPLOAD_WARNING,
    }
    if blank:
        out["cards_becoming_blank"] = len(blank)
    if sample:
        out["sample_after"] = sample
    out["confirm_token"] = _hash(
        [
            "restructure",
            _model_content(model),
            card_rows,
            out["ops"],
            deleted,
            len(reviewed),
            [[x["note_id"], x["_h"]] for x in losing],
            out["cards_to_create"],
            len(blank),
            note_count,
        ]
    )
    for x in out.get("data_loss_samples", []):
        x.pop("_h", None)
    return out


def restructure_apply(store: Store, name: str, ops: list, allow_script: bool) -> dict:
    col = store.col
    model = store.find_model(name)
    m = build_restructure(col, model, ops, allow_script)
    before = col.card_count()
    try:
        col.models.update_dict(m)
    except AnkiException as e:
        raise UserError(f"Anki refused the change: {anki_message(e)}") from e
    return {
        "note_type": m["name"],
        "applied": len(ops),
        "card_count_change": col.card_count() - before,
        "_state": {"model": _model_content(col.models.get(model["id"]))},
    }


# -- change_note_type -------------------------------------------------------


def _resolve_notes(store: Store, note_ids, query) -> list[int]:
    col = store.col
    if (note_ids is None) == (query is None or not query.strip()):
        raise UserError("Give exactly one of note_ids or query.")
    ids = (
        list(dict.fromkeys(note_ids))
        if note_ids is not None
        else store.find_ids(col.find_notes, query, "n.id asc")
    )
    if not ids:
        raise UserError("No notes match.")
    if len(ids) > MAX_CHANGE_NOTES:
        raise UserError(f"{len(ids)} notes; at most {MAX_CHANGE_NOTES} per call.")
    return ids


def _mapping(names_new, names_old, explicit: dict | None, what: str) -> list[int]:
    """Index into the old names for each new one; by name, then `explicit`
    ({new: old | None}). Never Anki's positional fallback."""
    explicit = explicit or {}
    unknown = sorted(set(explicit) - set(names_new))
    if unknown:
        raise UserError(f"{what}_map names unknown target {what}s {unknown}; targets: {names_new}")
    out = []
    for new in names_new:
        old = explicit.get(new, new if new in names_old else None)
        if old is not None and old not in names_old:
            raise UserError(f"{what}_map: no {what} {old!r} in the current note type {names_old}.")
        out.append(names_old.index(old) if old is not None else -1)
    used = [i for i in out if i >= 0]
    if len(used) != len(set(used)):
        raise UserError(f"Each current {what} can map to one target {what} only.")
    return out


def build_change(col: Collection, ids: list[int], to_note_type: str, field_map, template_map):
    """(request, old model, new model) for change_notetype_of_notes."""
    mids = set()
    for nid in ids:
        try:
            mids.add(col.get_note(nid).mid)
        except NotFoundError as e:
            raise UserError(f"Unknown note id {nid}") from e
    if len(mids) != 1:
        names = sorted(col.models.get(m)["name"] for m in mids)
        raise UserError(f"The notes have different note types {names}; one type per call.")
    old = col.models.get(mids.pop())
    new = _model_by_name(col, to_note_type)
    if new["id"] == old["id"]:
        raise UserError("The notes already have that note type.")
    if (old["type"] == MODEL_CLOZE) != (new["type"] == MODEL_CLOZE):
        raise UserError("Changing between cloze and standard note types is not supported.")
    info = col.models.change_notetype_info(old_notetype_id=old["id"], new_notetype_id=new["id"])
    req = info.input
    req.note_ids.extend(ids)
    fields = _mapping(list(info.new_field_names), list(info.old_field_names), field_map, "field")
    del req.new_fields[:]
    req.new_fields.extend(fields)
    if old["type"] != MODEL_CLOZE:
        tmpls = _mapping(
            list(info.new_template_names), list(info.old_template_names), template_map, "template"
        )
        del req.new_templates[:]
        req.new_templates.extend(tmpls)
    elif template_map:
        raise UserError("template_map does not apply to cloze note types.")
    return req, old, new


def _named(new_names, old_names, idx) -> dict:
    return {n: (old_names[i] if i >= 0 else None) for n, i in zip(new_names, idx, strict=True)}


def change_preview(
    store: Store,
    note_ids,
    query,
    to_note_type,
    field_map,
    template_map,
    allow_script,
    allow_card_loss,
    allow_data_loss,
) -> dict:
    ids = _resolve_notes(store, note_ids, query)
    build_change(store.col, ids, to_note_type, field_map, template_map)  # validate
    with snapshot(store.col) as col:
        req, old, new = build_change(col, ids, to_note_type, field_map, template_map)
        old_f = [f["name"] for f in old["flds"]]
        new_f = [f["name"] for f in new["flds"]]
        old_t = [t["name"] for t in old["tmpls"]]
        new_t = [t["name"] for t in new["tmpls"]]
        unmapped_fields = [n for i, n in enumerate(old_f) if i not in set(req.new_fields)]
        notes = [col.get_note(n) for n in ids]
        losing = [
            {"note_id": n.id, "first_field": first_field(n), "_h": note_hash(n)}
            for n in notes
            if any(n[f].strip() for f in unmapped_fields)
        ]
        before_ids = {c.id for n in notes for c in n.cards()}
        card_rows = sorted(card_state(col.get_card(c)) for c in before_ids)
        script_before = _script_sides(col, before_ids)
        if old["type"] != MODEL_CLOZE:
            gone = set(range(len(old_t))) - set(req.new_templates)
            deleted = sorted(c.id for n in notes for c in n.cards() if c.ord in gone)
        else:
            deleted = []
        loss, reviewed = _loss_report(col, deleted, losing, allow_card_loss, allow_data_loss)
        try:
            col.models.change_notetype_of_notes(req)
        except AnkiException as e:
            raise UserError(f"Anki refused the change: {anki_message(e)}") from e
        after_ids = {c.id for n in ids for c in col.get_note(n).cards()}
        script_after = _script_sides(col, after_ids)
        _refuse_new_script(script_after - script_before, allow_script)
        created = _by_template(col, after_ids - before_ids)
        first = col.get_note(ids[0])
        sample = {"note_id": first.id, "fields_after": {k: cut(v) for k, v in first.items()}}
        decks = sorted({col.decks.name(c.odid or c.did) for n in notes for c in n.cards()})
    out = {
        "from_note_type": old["name"],
        "to_note_type": new["name"],
        "notes": len(ids),
        "decks": decks[:20],
        "field_map": _named(new_f, old_f, list(req.new_fields)),
        "unmapped_old_fields": unmapped_fields,
        "cards_to_create": created,
        **loss,
        "sample": sample,
        "warning": FULL_UPLOAD_WARNING,
    }
    if old["type"] != MODEL_CLOZE:
        out["template_map"] = _named(new_t, old_t, list(req.new_templates))
    out["confirm_token"] = _hash(
        [
            "change",
            [[n.id, note_hash(n)] for n in notes],
            card_rows,
            _model_content(old),
            _model_content(new),
            list(req.new_fields),
            list(req.new_templates),
            deleted,
            len(reviewed),
            [x["note_id"] for x in losing],
            created,
        ]
    )
    for x in out.get("data_loss_samples", []):
        x.pop("_h", None)
    return out


def change_apply(store: Store, note_ids, query, to_note_type, field_map, template_map) -> dict:
    ids = _resolve_notes(store, note_ids, query)
    req, old, new = build_change(store.col, ids, to_note_type, field_map, template_map)
    try:
        store.col.models.change_notetype_of_notes(req)
    except AnkiException as e:
        raise UserError(f"Anki refused the change: {anki_message(e)}") from e
    return {
        "notes_changed": len(ids),
        "from_note_type": old["name"],
        "to_note_type": new["name"],
        "_state": {"mid": new["id"], "note_ids": ids},
    }


def state_holds(col: Collection, state: dict) -> bool:
    """Whether the collection has the applied change (after a rollback that
    may have downloaded an upload AnkiWeb did receive)."""
    if "model" in state:
        m = col.models.get(state["model"][0])
        return m is not None and _model_content(m) == state["model"]
    try:
        return all(col.get_note(n).mid == state["mid"] for n in state["note_ids"])
    except NotFoundError:
        return False
