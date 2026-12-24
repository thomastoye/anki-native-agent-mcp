"""Creating and editing note types without a full sync.

Adding, removing or reordering fields or templates, and changing the sort
field, mark the collection's schema as modified: AnkiWeb then demands a full
sync, which this server refuses while it has unsynced changes (see sync.py).
So a note type is created complete, and afterwards only the edits that sync
normally are offered: CSS, template HTML, renames. A schema guard undoes any
write that flips the schema anyway (e.g. after an Anki upgrade changes what
counts as a schema change).
"""

import copy
import os
import re
import shutil
import tempfile
from collections import Counter
from contextlib import contextmanager, suppress
from typing import Annotated, Literal

from anki.collection import Collection
from anki.errors import AnkiException
from pydantic import BaseModel, Field

from .errors import UserError
from .render import (
    contains_script,
    model_css_and_templates,
    refuse_markup_in_name,
    script_fragments,
)
from .sync import quiesce_media
from .tokens import digest

MODEL_CLOZE = 1
SAMPLE_CHARS = 600

_TAG = re.compile(r"<[^>]+>")


class NewTemplate(BaseModel):
    name: str
    front: str
    back: str


class SetCss(BaseModel):
    op: Literal["set_css"]
    css: str


class SetTemplate(BaseModel):
    op: Literal["set_template"]
    template: str
    front: str | None = None
    back: str | None = None


class RenameTemplate(BaseModel):
    op: Literal["rename_template"]
    template: str
    new_name: str


class RenameField(BaseModel):
    op: Literal["rename_field"]
    field: str
    new_name: str


class Rename(BaseModel):
    op: Literal["rename"]
    new_name: str


NoteTypeOp = Annotated[
    SetCss | SetTemplate | RenameTemplate | RenameField | Rename, Field(discriminator="op")
]


def anki_message(e: Exception) -> str:
    """Anki's errors are written for its GUI: HTML breaks and bidi isolates."""
    text = _TAG.sub(" ", str(e)).replace("⁨", "").replace("⁩", "")
    return re.sub(r"\s+", " ", text).strip()


def check_name(name: str, what: str) -> str:
    name = (name or "").strip()
    if not name:
        raise UserError(f"{what} must not be empty.")
    return refuse_markup_in_name(name, what)


# Anki's special template fields; a note field with one of these names would
# shadow it (or be shadowed) in templates.
_SPECIAL_FIELDS = {"tags", "type", "deck", "subdeck", "card", "cardflag", "cardid", "frontside"}
_BAD_FIELD_CHARS = set(':{}"')


def check_field_name(name: str) -> str:
    """Anki silently rewrites some names (drops ':', braces, a leading '#',
    '^' or '/'), which would defeat our uniqueness checks; refuse them."""
    name = check_name(name, "Field name")
    if name.lower() in _SPECIAL_FIELDS:
        raise UserError(f"{name!r} is a special field name in Anki templates; pick another.")
    if _BAD_FIELD_CHARS & set(name) or name[0] in "#^/":
        raise UserError(
            f'Field name {name!r} has a character Anki does not allow (: {{ }} " anywhere, '
            "or # ^ / at the start)."
        )
    return name


def _check_unique(names: list[str], what: str) -> None:
    seen = set()
    for n in names:
        if n in seen:
            raise UserError(f"Duplicate {what} name {n!r}.")
        seen.add(n)


def refuse_template_script(allow_script: bool, after: list[str], before: list[str] = ()) -> None:
    """Refuse a changed template/CSS text that contains script, also script
    that was already there; texts left as they were are not checked."""
    unchanged = set(before)
    if not allow_script and contains_script(*(t for t in after if t not in unchanged)):
        raise UserError(
            "The new template/CSS contains JavaScript (<script>, an on…= attribute, "
            "javascript:, an iframe/object/embed, …). Card JavaScript runs on every device "
            "the person reviews on. Ask the person first; pass allow_script=true only if "
            "they agree."
        )


class NoteTypes:
    def __init__(self, store):
        self.store = store
        self.col: Collection = store.col

    # -- create ------------------------------------------------------------

    def create(
        self,
        name: str,
        fields: list[str],
        templates: list[NewTemplate],
        kind: str = "standard",
        css: str | None = None,
        sort_field: str | None = None,
        allow_script: bool = False,
    ) -> dict:
        mm = self.col.models
        name = check_name(name, "Note type name")
        if mm.by_name(name) is not None:
            raise UserError(
                f"A note type named {name!r} exists. Use update_note_type to change it, "
                "or pick another name."
            )
        if kind not in ("standard", "cloze"):
            raise UserError("kind must be 'standard' or 'cloze'.")
        fields = [check_field_name(f) for f in fields]
        if not fields:
            raise UserError("A note type needs at least one field.")
        _check_unique(fields, "field")
        if not templates:
            raise UserError("A note type needs at least one template.")
        if kind == "cloze" and len(templates) != 1:
            raise UserError("A cloze note type has exactly one template.")
        _check_unique([check_name(t.name, "Template name") for t in templates], "template")
        sort_field = sort_field.strip() if sort_field is not None else None
        if sort_field is not None and sort_field not in fields:
            raise UserError(f"sort_field {sort_field!r} is not one of the fields {fields}.")
        refuse_template_script(
            allow_script, [css or "", *(x for t in templates for x in (t.front, t.back))]
        )

        model = mm.new(name)
        if kind == "cloze":
            model["type"] = MODEL_CLOZE
        for f in fields:
            mm.add_field(model, mm.new_field(f))
        for t in templates:
            tmpl = mm.new_template(t.name.strip())
            tmpl["qfmt"], tmpl["afmt"] = t.front, t.back
            mm.add_template(model, tmpl)
        if css is not None:
            model["css"] = css
        if sort_field is not None:
            model["sortf"] = fields.index(sort_field)
        with SchemaGuard(self.col):
            try:
                mm.add_dict(model)
            except AnkiException as e:
                raise UserError(f"Anki refused the note type: {anki_message(e)}") from e
        created = mm.by_name(name)
        return {
            "id": created["id"],
            "name": created["name"],
            "kind": kind,
            "fields": mm.field_names(created),
            "templates": [t["name"] for t in created["tmpls"]],
        }

    # -- update ------------------------------------------------------------

    def preview(self, name: str, ops: list, allow_script: bool = False) -> dict:
        """Apply the ops to a throwaway copy of the collection and measure what
        changed there. Exact (Anki itself decides which cards a template
        generates), and the real collection is never touched, so nothing can
        reach AnkiWeb even if the preview fails half-way."""
        model = self._model(name)
        names = [t["name"] for t in model["tmpls"]]
        touched = _touched_templates(names, ops)
        sample_nid = next(iter(self.col.models.nids(model["id"])), None)
        before = self._samples(self.col, sample_nid, touched, names)
        m = self._measure(model, ops, allow_script, sample_nid, touched, names)
        all_decks = self._decks_of_type(model["id"])
        result = {
            "note_type": model["name"],
            "ops": [op.model_dump() for op in ops],
            "note_count": self.col.models.use_count(model),
            "decks": all_decks[:20],
            "cards_to_create": m["per_template"],
            "new_cards_by_deck": m["per_deck"],
            "confirm_token": _token(model, ops, m),
        }
        if m["blank_template"]:
            result["cards_becoming_blank"] = m["blank_template"]
            result["blank_cards_by_deck"] = m["blank_deck"]
            result["warning"] = (
                "Some existing cards would render an empty front. Anki keeps them (they "
                "show up blank in reviews) until the person runs Tools > Empty Cards."
            )
        if all_decks[20:]:
            result["more_decks"] = len(all_decks) - 20
        if sample_nid is not None and touched:
            result["sample"] = {"note_id": sample_nid, "before": before, "after": m["samples"]}
        return result

    def update(self, name: str, ops: list, confirm_token: str, allow_script: bool = False) -> dict:
        """Measure again on a fresh copy: the token pins the note type, the ops
        and the outcome (cards per template and deck), so a change that would
        now create different cards than the person approved is refused."""
        model = self._model(name)
        names = [t["name"] for t in model["tmpls"]]
        m = self._measure(model, ops, allow_script, None, [], names)
        if confirm_token != _token(model, ops, m):
            raise UserError(
                "confirm_token does not match: the note type, its notes or the ops "
                "changed since the preview, so the outcome would differ from what was "
                "shown. Call update_note_type with dry_run=true again."
            )
        before = self.col.card_count()
        self._apply(model, ops, allow_script)
        return {
            "note_type": self.col.models.get(model["id"])["name"],
            "applied": len(ops),
            "cards_created": self.col.card_count() - before,
        }

    def _measure(self, model, ops, allow_script, sample_nid, touched, names) -> dict:
        with snapshot(self.col) as copy:
            nt = NoteTypes(type(self.store)(copy))
            copy_model = copy.models.get(model["id"])
            before_ids = set(copy.find_cards(f"mid:{model['id']}"))
            empty_before = empty_cards(copy, before_ids)
            # Script a rendered card did not have before: the template text
            # check in _apply misses what only appears once fields are filled
            # in. Every note of the type, full output (not the cut samples),
            # in the preview and again in the real call. Script that was
            # already there is not the agent's doing and is not refused.
            scan_ords = _touched_templates(names, ops)
            script_before = _script_cards(copy, model["id"], scan_ords)
            nt._apply(copy_model, ops, allow_script)
            new_script = _script_cards(copy, model["id"], scan_ords) - script_before
            if new_script and not allow_script:
                sides = sorted({k[:3] for k in new_script})
                examples = sides[:5]
                raise UserError(
                    f"After this change, {len(sides)} card side(s) would contain "
                    f"JavaScript they did not have before (note id, card ord, side: "
                    f"{examples}), which runs "
                    "on every device the person reviews on. Ask the person first; pass "
                    "allow_script=true only if they agree."
                )
            after_model = copy.models.get(model["id"])
            new_ids = set(copy.find_cards(f"mid:{model['id']}")) - before_ids
            per_template, per_deck = _tally(copy, after_model, new_ids)
            # Anki never deletes a card whose front no longer renders; it stays
            # in the person's reviews as a blank card until Empty Cards is run.
            blank = empty_cards(copy, before_ids) - empty_before
            blank_template, blank_deck = _tally(copy, after_model, blank)
            samples = self._samples(copy, sample_nid, touched, names)
        return {
            "per_template": per_template,
            "per_deck": per_deck,
            "blank_template": blank_template,
            "blank_deck": blank_deck,
            "samples": samples,
        }

    def _decks_of_type(self, mid: int) -> list[str]:
        # One search per deck instead of loading every card of the type.
        return sorted(
            d.name
            for d in self.col.decks.all_names_and_ids()
            if self.col.find_cards(f"mid:{mid} did:{d.id}")
        )

    # -- internals ---------------------------------------------------------

    def _model(self, name: str) -> dict:
        return self.store.find_model(name)

    def _apply(self, model: dict, ops: list, allow_script: bool) -> None:
        if not ops:
            raise UserError("No ops given.")
        mm = self.col.models
        m = copy.deepcopy(model)
        for op in ops:
            apply_edit_op(mm, m, op)
        refuse_template_script(
            allow_script, model_css_and_templates(m), model_css_and_templates(model)
        )
        with SchemaGuard(self.col):
            try:
                mm.update_dict(m)
            except AnkiException as e:
                raise UserError(f"Anki refused the change: {anki_message(e)}") from e

    @staticmethod
    def _samples(col, nid, ords: list[int], names: list[str]) -> dict:
        """Rendered sample per template, keyed by the template's name before
        the ops (a rename_template must not make before/after disagree)."""
        if nid is None:
            return {}
        note = col.get_note(nid)
        out = {}
        for ord_ in ords:
            r = note.ephemeral_card(ord_).render_output()
            out[names[ord_]] = {"question": cut(r.question_text), "answer": cut(r.answer_text)}
        return out


def apply_edit_op(mm, m: dict, op) -> None:
    """Apply one update_note_type op to the note type dict `m` (in memory)."""
    if isinstance(op, SetCss):
        m["css"] = op.css
    elif isinstance(op, SetTemplate):
        t = find_template(m, op.template)
        if op.front is None and op.back is None:
            raise UserError("set_template needs front and/or back.")
        if op.front is not None:
            t["qfmt"] = op.front
        if op.back is not None:
            t["afmt"] = op.back
    elif isinstance(op, RenameTemplate):
        t = find_template(m, op.template)
        new = check_name(op.new_name, "Template name")
        if any(x["name"] == new for x in m["tmpls"] if x is not t):
            raise UserError(f"A template named {new!r} exists.")
        t["name"] = new
    elif isinstance(op, RenameField):
        names = mm.field_names(m)
        if op.field not in names:
            raise UserError(f"Unknown field {op.field!r}; fields: {names}")
        new = check_field_name(op.new_name)
        if new in names and new != op.field:
            raise UserError(f"A field named {new!r} exists.")
        mm.rename_field(m, m["flds"][names.index(op.field)], new)
    elif isinstance(op, Rename):
        new = check_name(op.new_name, "Note type name")
        other = mm.by_name(new)
        if other is not None and other["id"] != m["id"]:
            raise UserError(f"A note type named {new!r} exists.")
        m["name"] = new
    else:  # pragma: no cover - pydantic rejects unknown ops
        raise UserError(f"Unknown op {op!r}")


class SchemaGuard:
    """Undo a write that marked the schema modified: it would need a full
    sync, which this server does not do outside the dedicated tools."""

    def __init__(self, col: Collection):
        self.col = col

    def __enter__(self):
        self.before = self.col.schema_changed()
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None and not self.before and self.col.schema_changed():
            # The guarded block is one add_dict/update_dict, i.e. one undo step.
            # Check the outcome rather than trust the step's (translated) label.
            with suppress(AnkiException):
                self.col.undo()
            if self.col.schema_changed():
                raise RuntimeError(
                    "A note type change marked the schema modified and could not be "
                    "undone. The next sync will be refused; use unsynced_changes and "
                    "sync_force_pull to recover."
                )
            raise UserError(
                "Refused: this change would require a full sync of the whole collection "
                "(it changes the note type's structure). Nothing was changed. Use "
                "restructure_note_type, which previews the change and then uploads the "
                "collection to AnkiWeb."
            )
        return False


def _touched_templates(names: list[str], ops: list) -> list[int]:
    """Ords of the templates whose rendering the ops change, resolving
    template names in op order (a set_template may follow a rename)."""
    current = list(names)
    out = set()
    for op in ops:
        if isinstance(op, RenameTemplate) and op.template in current:
            current[current.index(op.template)] = op.new_name
        elif isinstance(op, SetTemplate) and op.template in current:
            out.add(current.index(op.template))
        elif isinstance(op, SetCss):
            out.add(0)
    return sorted(out)


def _script_cards(col: Collection, mid: int, ords: list[int]) -> Counter:
    """(note id, card ord, side, fragment) -> count, for each full rendered
    question/answer of the given templates. Per side, so moving script from
    the answer onto the question counts as new; a multiset, so adding script
    to a side that has some counts as new. Cloze: every cloze card."""
    out: Counter = Counter()
    if not ords:
        return out
    cloze = col.models.get(mid)["type"] == MODEL_CLOZE
    for nid in col.models.nids(mid):
        note = col.get_note(nid)
        card_ords = sorted({c.ord for c in note.cards()} | {0}) if cloze else ords
        for ord_ in card_ords:
            r = note.ephemeral_card(ord_).render_output()
            for side, text in (("question", r.question_text), ("answer", r.answer_text)):
                for frag, n in script_fragments(text).items():
                    out[(nid, ord_, side, frag)] += n
    return out


@contextmanager
def snapshot(col: Collection):
    """A throwaway copy of the collection, next to it (same disk). Closing
    through Anki's API writes everything into the one database file, which is
    then copied as a plain file; the collection is reopened before anything
    else happens (the service lock is held). Nothing done to the copy can
    reach the real collection or AnkiWeb."""
    folder = tempfile.mkdtemp(prefix=".preview-", dir=os.path.dirname(col.path))
    try:
        path = os.path.join(folder, "collection.anki2")
        src = col.path
        quiesce_media(col)
        col.close(downgrade=False)
        try:
            shutil.copyfile(src, path)
        finally:
            _reopen(col)
        copy = Collection(path)
        try:
            yield copy
        finally:
            copy.close()
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _reopen(col: Collection) -> None:
    try:
        col.reopen()
    except Exception:
        # One retry; if it fails again the service's next call retries too
        # (AnkiService._require_col), so the server does not stay dead.
        col.reopen()


def empty_cards(col: Collection, among: set[int]) -> set[int]:
    return {cid for n in col.get_empty_cards().notes for cid in n.card_ids if cid in among}


def _tally(col: Collection, model: dict, card_ids) -> tuple[dict[str, int], dict[str, int]]:
    per_template: dict[str, int] = {}
    per_deck: dict[str, int] = {}
    for cid in sorted(card_ids):
        card = col.get_card(cid)
        t = model["tmpls"][min(card.ord, len(model["tmpls"]) - 1)]["name"]
        if model["type"] == MODEL_CLOZE:
            t = f"{t} c{card.ord + 1}"
        per_template[t] = per_template.get(t, 0) + 1
        d = col.decks.name(card.did)
        per_deck[d] = per_deck.get(d, 0) + 1
    return per_template, per_deck


def find_template(model: dict, name: str) -> dict:
    for t in model["tmpls"]:
        if t["name"] == name:
            return t
    raise UserError(f"Unknown template {name!r}; templates: {[t['name'] for t in model['tmpls']]}")


def cut(text: str) -> str:
    if len(text) <= SAMPLE_CHARS:
        return text
    return f"{text[:SAMPLE_CHARS]}…[+{len(text) - SAMPLE_CHARS} chars]"


def _token(model: dict, ops: list, measured: dict) -> str:
    """Pins what the preview showed: the note type's content, the ops, and
    their outcome (cards per template and deck). Bookkeeping keys (mod, usn,
    last-used deck) move on syncs and note adds without changing anything the
    person approved, so they stay out."""
    content = {
        "id": model["id"],
        "name": model["name"],
        "type": model["type"],
        "sortf": model["sortf"],
        "css": model["css"],
        "fields": [f["name"] for f in model["flds"]],
        "templates": [[t["name"], t["qfmt"], t["afmt"]] for t in model["tmpls"]],
    }
    outcome = [
        measured["per_template"],
        measured["per_deck"],
        measured["blank_template"],
        measured["blank_deck"],
    ]
    return digest(content, [op.model_dump() for op in ops], outcome)
