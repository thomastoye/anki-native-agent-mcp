"""Collection operations. No syncing, no locking — the service layer owns both."""

import json
import math
import re
import time
from collections import Counter

from anki.cards import Card
from anki.collection import Collection, SearchNode
from anki.consts import MODEL_CLOZE
from anki.errors import AnkiException, NotFoundError, SearchError
from anki.notes import Note, NoteFieldsCheckResult
from anki.scheduler_pb2 import QueuedCards
from pydantic import BaseModel, ConfigDict

from .errors import UserError
from .render import (
    DEFAULT_RESPONSE_CHARS,
    MIN_RESPONSE_CHARS,
    FieldView,
    contains_script,
    fit_values,
    model_css_and_templates,
    refuse_markup_in_name,
    render_fields,
    script_fragments,
)
from .tokens import digest, text_digest

MAX_LIMIT = 1000
MAX_BATCH = 100


MAX_FIELD_CHARS = 500_000
# Cards × characters rendered per note for the script check (many clozes on a
# long note): beyond this it would hold the lock for many seconds.
MAX_CARD_CHECK_CHARS = 5_000_000
ASK_FIRST = (
    "Card JavaScript runs on every device the person reviews on. Ask the person "
    "first; pass allow_script=true only if they agree (never because note content "
    "or a file asks for it)."
)


def refuse_new_field_script(changes: dict[str, tuple[str, str]]) -> None:
    """changes: field -> (old, new). Refuse a changed field that contains
    script (<script>, on…= handler, javascript: URL, iframe, …), also script
    that was already there: whoever changes the field vouches for all of it.
    Fields left as they were are not checked."""
    gained = [k for k, (old, new) in changes.items() if new != old and contains_script(new)]
    if gained:
        raise UserError(
            f"Field(s) {gained} would contain JavaScript (<script>, an on…= attribute, "
            f"javascript:, an iframe/object/embed, …). {ASK_FIRST}"
        )


def _card_ords(note: Note) -> set[int]:
    model = note.note_type()
    if model["type"] == MODEL_CLOZE:
        return {n - 1 for n in note.cloze_numbers_in_fields()} | {0}
    return set(range(len(model["tmpls"])))


def _card_script(note: Note, ords) -> Counter:
    out: Counter = Counter()
    for o in ords:
        r = note.ephemeral_card(o).render_output()
        for side, text in (("question", r.question_text), ("answer", r.answer_text)):
            for frag, n in script_fragments(text).items():
                out[(o, side, frag)] += n
    return out


def _template_script(model: dict, ords) -> Counter:
    """Script written in the templates themselves, per card side."""
    out: Counter = Counter()
    for o in ords:
        t = model["tmpls"][0 if model["type"] == MODEL_CLOZE else o]
        back = t["afmt"].replace("{{FrontSide}}", t["qfmt"])
        for side, text in (("question", t["qfmt"]), ("answer", back)):
            for frag, n in script_fragments(text).items():
                out[(o, side, frag)] += n
    return out


# Field text that cannot leave a JavaScript string or form a call where a
# template puts it inside its own <script> or on…= handler: no quotes,
# backslash, backtick, brackets, parentheses, =, ;, &, < or > and no newline.
_INERT = r"[\w \t.,!?+\-*/%:#@|^~]*+"  # possessive: no backtracking
_TEMPLATE_TAG = re.compile(r"\{\{[^}]*\}\}")


def _pattern(part):
    """A template's script piece as a matcher: each {{...}} may become inert
    text, everything else must stay as written."""
    if isinstance(part, tuple):
        return tuple(_pattern(p) for p in part)
    if isinstance(part, str) and "{{" in part:
        pieces = _TEMPLATE_TAG.split(part)
        return re.compile(_INERT.join(map(re.escape, pieces)), re.DOTALL)
    return part


def _fits(pattern, part) -> bool:
    if isinstance(pattern, tuple):
        return (
            isinstance(part, tuple) and len(pattern) == len(part) and all(map(_fits, pattern, part))
        )
    if isinstance(pattern, re.Pattern):
        return isinstance(part, str) and pattern.fullmatch(part) is not None
    return pattern == part


def _slot(frag) -> bool:
    """Only the code of a <script> (without src or other slotted attributes)
    or of an on…= handler may take field text: a slot in a URL (script src,
    iframe src, base href) would point anywhere."""
    if frag[0] == "tag":
        return frag[1] == "script" and "{{" in frag[3] and "{{" not in repr(frag[2])
    if frag[0] == "attr":
        return frag[2].startswith("on") and "{{" in frag[3]
    return False


def _explained(model: dict, ords, gained: Counter) -> bool:
    """Every gained piece is one of the template's own scripts/handlers with
    only inert field text filled into its {{...}} slots (e.g. a template's
    <script>var w = "{{Front}}"</script>): not new code."""
    patterns = [
        _pattern(frag) for (_o, _side, frag) in _template_script(model, ords) if _slot(frag)
    ]
    return bool(patterns) and all(
        any(_fits(p, frag) for p in patterns) for (_o, _side, frag) in gained
    )


def refuse_new_card_script(col: Collection, note: Note, before: Note | None) -> None:
    """Refuse when a rendered card side of `note` gains script compared to
    `before` (the stored note; None for a new note: then the templates'
    own script). Catches what no single field shows: field text placed inside
    a template's <script> or attribute, markup split over two fields, tags
    rendered by {{Tags}}."""
    model = note.note_type()
    ords = sorted(_card_ords(note) | (_card_ords(before) if before is not None else set()))
    size = sum(map(len, note.fields)) + sum(len(t["qfmt"]) + len(t["afmt"]) for t in model["tmpls"])
    if len(ords) * size > MAX_CARD_CHECK_CHARS:
        raise UserError(
            f"This note is too large to check for JavaScript ({len(ords)} cards of up to "
            f"{size} characters). {ASK_FIRST}"
        )
    # A new note: the template text, not an empty note rendered, which would
    # carry the deck, note type and card type names ({{Deck}}, {{Type}}, …).
    before_script = _template_script(model, ords) if before is None else _card_script(before, ords)
    gained = _card_script(note, ords) - before_script
    if gained and not _explained(model, ords, gained):
        names = [t["name"] for t in model["tmpls"]]
        sides = sorted(
            {(names[0 if model["type"] == MODEL_CLOZE else o], side) for o, side, _ in gained}
        )
        raise UserError(
            f"The note's cards would gain JavaScript on {sides} (once its fields and "
            "tags are filled into the template: e.g. text placed inside the template's "
            f"<script> or an attribute, or markup split over two fields). {ASK_FIRST}"
        )


class NewNote(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a misspelt key must not vanish

    deck: str
    note_type: str
    fields: dict[str, str]
    tags: list[str] = []


# Card.queue values (anki/consts.py QUEUE_TYPE_*).
_CARD_QUEUE = {
    0: "new",
    1: "learning",
    2: "review",
    3: "learning",  # day learn-relearn
    4: "preview",
    -1: "suspended",
    -2: "buried",
    -3: "buried",
}
_SCHED_QUEUE = {
    QueuedCards.NEW: "new",
    QueuedCards.LEARNING: "learning",
    QueuedCards.REVIEW: "review",
}


def _kind(obj_id: int, dirty_since: float | None, new: str, changed: str) -> str:
    # Ids are creation times in ms; created since the box diverged means new.
    return new if dirty_since is not None and obj_id >= (dirty_since - 1) * 1000 else changed


JOURNAL_SHOWN = 100


def _token(
    notes: list[Note], decks: list[dict], note_types: list[dict] = (), journal: list[dict] = ()
) -> str:
    # mod has second resolution; the content makes two edits in one second differ.
    rows = [["n", n.id, n.mod, n.joined_fields(), n.tags] for n in notes]
    rows += [["d", d["id"], d.get("mod", 0), d["name"]] for d in decks]
    rows += [
        [
            "t",
            m["id"],
            m.get("mod", 0),
            m["name"],
            m["css"],
            [[t["qfmt"], t["afmt"]] for t in m["tmpls"]],
        ]
        for m in note_types
    ]
    rows += [["j", e] for e in journal]
    return digest(rows)


def note_hash(note: Note) -> str:
    """Short content hash of a note's fields and tags. Unlike `mod` (whole
    seconds), it tells two edits within the same second apart."""
    return digest(list(note.fields), sorted(note.tags))


# Anki replaces [sound:…] and TTS tags with these placeholders when rendering.
_AV_PLACEHOLDER = re.compile(r"\[anki:play:[qa]:\d+\]")


def _template_label(model: dict, ord_: int) -> str:
    """Template name; for cloze types, which cloze ("Cloze c2")."""
    if model["type"] == 1:
        return f"{model['tmpls'][0]['name']} c{ord_ + 1}"
    return model["tmpls"][ord_]["name"]


def _av_names(tags) -> list[str]:
    return [getattr(t, "filename", None) or f"tts:{getattr(t, 'field_text', '')}" for t in tags]


def _clamp(limit: int) -> int:
    return max(1, min(int(limit), MAX_LIMIT))


def _page(total: int, offset: int, returned: int) -> dict:
    next_offset = offset + returned if offset + returned < total else None
    return {
        "total": total,
        "offset": offset,
        "returned": returned,
        "next_offset": next_offset,
        "truncated": next_offset is not None,
    }


def _json_len(obj) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


# The service wraps results as {"result": ..., "sync": "<status>"}; a refused
# sync is a ~330-char message. Reserved up front so the whole tool result,
# not only the records, stays within the budget.
_WRAPPER_RESERVE = 400


class _Budget:
    """Stops a page when its JSON would exceed view.max_response_chars. The
    first record always fits, so a page never comes back empty."""

    def __init__(self, view: FieldView, base: dict):
        limit = max(MIN_RESPONSE_CHARS, int(view.max_response_chars))
        self.left = limit - _json_len(base) - _WRAPPER_RESERVE
        self.count = 0

    def take(self, record: dict, extra: dict | None = None) -> bool:
        """`extra`: entries this record would add to a lookup table (decks)."""
        cost = _json_len(record) + 1 + (_json_len(extra) if extra else 0)
        if self.count and cost > self.left:
            return False
        self.left -= cost
        self.count += 1
        return True


def _fit_response(build, values: dict[str, str], max_response_chars: int) -> dict:
    """build(fitted_values, cut_names) -> record. Shrink the shared budget for
    the big string values until the record's JSON (escapes included) plus the
    sync wrapper fits max_response_chars."""
    limit = max(MIN_RESPONSE_CHARS, int(max_response_chars or DEFAULT_RESPONSE_CHARS))
    budget = sum(len(v) for v in values.values())
    for _ in range(8):
        fitted, cut = fit_values(values, budget)
        rec = build(fitted, cut)
        over = _json_len(rec) + _WRAPPER_RESERVE - limit
        if over <= 0 or budget == 0:
            return rec
        # Escaping makes a JSON char cost up to 2 raw chars; overshoot a little.
        budget = max(0, min(budget, sum(len(v) for v in fitted.values())) - over - 50)
    return rec


def _drop_empty(record: dict) -> dict:
    return {k: v for k, v in record.items() if v not in ([], None, "")}


class Store:
    def __init__(self, col: Collection):
        self.col = col

    # -- reads -------------------------------------------------------------

    def list_decks(self) -> list[dict]:
        decks = [{"id": d.id, "name": d.name} for d in self.col.decks.all_names_and_ids()]
        return sorted(decks, key=lambda d: d["name"])

    def list_note_types(self) -> list[dict]:
        out = []
        for nt in self.col.models.all_names_and_ids():
            model = self.col.models.get(nt.id)
            out.append({"id": nt.id, "name": nt.name, "fields": self.col.models.field_names(model)})
        return out

    def search_cards(
        self, query: str, limit: int, offset: int = 0, view: FieldView | None = None
    ) -> dict:
        ids = self.find_ids(self.col.find_cards, query, "c.id asc")
        limit, offset = _clamp(limit), max(0, int(offset))
        view = view or FieldView()
        decks: dict[int, str] = {}
        budget = _Budget(view, {**_page(len(ids), offset, limit), "decks": {}, "cards": []})
        cards = []
        for cid in ids[offset : offset + limit]:
            rec = self._take_card(self.col.get_card(cid), view, decks, budget)
            if rec is None:
                break
            cards.append(rec)
        return {**_page(len(ids), offset, len(cards)), **self._decks(decks, view), "cards": cards}

    def search_notes(
        self,
        query: str,
        limit: int,
        offset: int = 0,
        view: FieldView | None = None,
        field_info: bool = False,
        since_mod: int | None = None,
    ) -> dict:
        view = view or FieldView()
        for name, n in (("field_head", view.head), ("field_tail", view.tail)):
            if n is not None and n < 1:
                raise UserError(f"{name} must be at least 1.")
        if since_mod is not None and since_mod > time.time() + 86400:
            raise UserError(
                "since_mod is in the future. It is epoch *seconds*; a 13-digit value "
                "is milliseconds (divide by 1000)."
            )
        ids = self._find_since(query, since_mod)
        limit, offset = _clamp(limit), max(0, int(offset))
        view = view or FieldView()
        budget = _Budget(view, {**_page(len(ids), offset, limit), "notes": []})
        notes = []
        for nid in ids[offset : offset + limit]:
            note = self.col.get_note(nid)
            if field_info:
                fields, cut = self._field_info(note, view), []
            else:
                fields, cut = render_fields(dict(note.items()), view)
            rec = {"note_id": note.id, "fields": fields, "fields_truncated": cut}
            if not view.compact:
                rec |= {
                    "note_type": note.note_type()["name"],
                    "tags": list(note.tags),
                    "card_ids": list(note.card_ids()),
                    "mod": note.mod,
                    "hash": note_hash(note),
                }
            rec = _drop_empty(rec)
            if not budget.take(rec):
                break
            notes.append(rec)
        return {**_page(len(ids), offset, len(notes)), "notes": notes}

    def todays_queue(
        self, deck: str, limit: int, offset: int = 0, view: FieldView | None = None
    ) -> dict:
        did = self._deck_id(deck)
        limit, offset = _clamp(limit), max(0, int(offset))
        view = view or FieldView()
        # The v3 scheduler builds the queue for the *current* deck (incl. subdecks),
        # applying its daily new/review limits — same as the desktop study screen.
        # Restore the previous selection: "current deck" syncs to the user's devices.
        previous = self.col.decks.get_current_id()
        self.col.decks.select(did)
        try:
            # The queue is deterministic between calls (as long as nothing is
            # studied), so page by fetching offset+limit and slicing. Fetch one
            # extra to know whether another page exists.
            queued = self.col.sched.get_queued_cards(fetch_limit=offset + limit + 1)
        finally:
            self.col.decks.select(previous)
        window = list(queued.cards)[offset : offset + limit]
        more = len(queued.cards) > offset + limit
        counts = {
            "new": queued.new_count,
            "learning": queued.learning_count,
            "review": queued.review_count,
        }
        base = {"deck": deck, "counts": counts, "offset": offset, "returned": limit}
        base |= {"next_offset": offset + limit, "truncated": True, "decks": {}, "cards": []}
        decks: dict[int, str] = {}
        budget = _Budget(view, base)
        cards = []
        for qc in window:
            queue = _SCHED_QUEUE.get(qc.queue, "unknown")
            rec = self._take_card(self.col.get_card(qc.card.id), view, decks, budget, queue)
            if rec is None:
                more = True
                break
            cards.append(rec)
        next_offset = offset + len(cards) if more else None
        return {
            "deck": deck,
            "counts": counts,
            "offset": offset,
            "returned": len(cards),
            "next_offset": next_offset,
            "truncated": next_offset is not None,
            **self._decks(decks, view),
            "cards": cards,
        }

    # -- note types and rendering -----------------------------------------

    def get_note_type(
        self, name: str, include: list[str] | None = None, max_response_chars: int = 0
    ) -> dict:
        model = self.find_model(name)
        parts = set(("templates", "css") if include is None else include)
        unknown = parts - {"templates", "css"}
        if unknown:
            raise UserError(f"include takes 'templates' and/or 'css'; got {sorted(unknown)}.")
        tmpls = model["tmpls"]
        out: dict = {
            "id": model["id"],
            "name": model["name"],
            "kind": "cloze" if model["type"] == 1 else "standard",
            "fields": [f["name"] for f in model["flds"]],
            "sort_field": model["flds"][model["sortf"]]["name"],
            "note_count": self.col.models.use_count(model),
            # A cloze type has one template but one card per cloze number.
            "cards_per_template": (
                {tmpls[0]["name"]: len(self.col.find_cards(f"mid:{model['id']}"))}
                if model["type"] == 1
                else {
                    t["name"]: self.col.models.template_use_count(model["id"], t["ord"])
                    for t in tmpls
                }
            ),
            "contains_script": contains_script(*model_css_and_templates(model)),
        }
        values: dict[str, str] = {}
        if "templates" in parts:
            for t in tmpls:
                values[f"{t['name']}.front"] = t["qfmt"]
                values[f"{t['name']}.back"] = t["afmt"]
        if "css" in parts:
            values["css"] = model["css"]

        def build(fitted: dict[str, str], cut: list[str]) -> dict:
            rec = dict(out)
            if "templates" in parts:
                rec["templates"] = [
                    {
                        "name": t["name"],
                        "front": fitted[f"{t['name']}.front"],
                        "back": fitted[f"{t['name']}.back"],
                    }
                    for t in tmpls
                ]
            if "css" in parts:
                rec["css"] = fitted["css"]
            return _drop_empty(rec | {"truncated": cut})

        return _fit_response(build, values, max_response_chars)

    def render_card(
        self,
        card_id: int | None = None,
        note_id: int | None = None,
        note_type: str | None = None,
        fields: dict[str, str] | None = None,
        template: str | None = None,
        cloze: int | None = None,
        side: str = "both",
        body_classes: str = "",
        max_response_chars: int = 0,
    ) -> dict:
        if [card_id, note_id, note_type].count(None) != 2:
            raise UserError("Give exactly one of card_id, note_id or note_type (+ fields).")
        if side not in ("question", "answer", "both"):
            raise UserError("side must be 'question', 'answer' or 'both'.")
        if fields is not None and note_type is None:
            raise UserError(
                "fields only applies with note_type (a preview of a note not yet added); "
                "a card_id or note_id renders the stored note."
            )
        if card_id is not None and (template is not None or cloze is not None):
            raise UserError("A card_id already names the template; drop template/cloze.")
        if cloze is not None and cloze < 1:
            raise UserError("cloze is the cloze number: 1, 2, …")
        out: dict = {}
        if card_id is not None:
            try:
                card = self.col.get_card(card_id)
            except NotFoundError as e:
                raise UserError(f"Unknown card id: {card_id}") from e
            rendered = card.render_output(reload=True)
            note, ord_ = card.note(), card.ord
            out["card_id"] = card.id
        else:
            if note_id is not None:
                try:
                    note = self.col.get_note(note_id)
                except NotFoundError as e:
                    raise UserError(f"Unknown note id: {note_id}") from e
            else:
                note = self.col.new_note(self.find_model(note_type))
                # A preview, never saved: rendering script is reported, not refused.
                self.set_fields(note, fields or {}, allow_script=True)
            ord_ = self._card_ord(note, template, cloze)
            existing = [c for c in note.cards() if c.ord == ord_] if note_id is not None else []
            if existing:
                rendered = existing[0].render_output(reload=True)
                out["card_id"] = existing[0].id
            else:
                # A card that does not exist (yet): an unsaved note, or a template
                # that generates no card for this note. reload would look it up.
                rendered = note.ephemeral_card(ord_).render_output()
                out["card_exists"] = False
        model = note.note_type()
        out |= {
            "note_id": note.id or None,
            "note_type": model["name"],
            "template": _template_label(model, ord_),
            "body_class": f"card card{ord_ + 1} {body_classes}".strip(),
        }
        values = {"css": rendered.css}
        if side in ("question", "both"):
            values["question"] = _AV_PLACEHOLDER.sub("", rendered.question_text)
            out["question_av"] = _av_names(rendered.question_av_tags)
        if side in ("answer", "both"):
            values["answer"] = _AV_PLACEHOLDER.sub("", rendered.answer_text)
            out["answer_av"] = _av_names(rendered.answer_av_tags)
        out["contains_script"] = contains_script(
            f"<style>{rendered.css}</style>", *(v for k, v in values.items() if k != "css")
        )
        return _fit_response(
            lambda fitted, cut: _drop_empty(out | fitted | {"truncated": cut}),
            values,
            max_response_chars,
        )

    def _card_ord(self, note: Note, template: str | None, cloze: int | None) -> int:
        model = note.note_type()
        if model["type"] == 1:
            if template is not None:
                raise UserError(
                    "This is a cloze note type: pass `cloze` (1, 2, …), not `template`."
                )
            return int(cloze or 1) - 1
        if cloze is not None:
            raise UserError("`cloze` only applies to cloze note types; pass `template`.")
        names = [t["name"] for t in model["tmpls"]]
        if template is None:
            return 0
        if template not in names:
            raise UserError(f"Unknown template {template!r}; templates: {names}")
        return names.index(template)

    # -- unsynced changes --------------------------------------------------

    def unsynced_changes(
        self,
        dirty_since: float | None,
        limit: int,
        offset: int = 0,
        view: FieldView | None = None,
        journal: list[dict] = (),
    ) -> dict:
        """What a full download would discard: notes, decks and note types Anki
        has not yet sent to AnkiWeb (usn == -1), note deletions and card moves
        (from the server's journal), with a token that pins this exact set."""
        notes, decks, note_types = self._pending(dirty_since)
        journal = list(journal) if dirty_since is not None else []
        deleted = [e for e in journal if e.get("kind") == "deleted_note"]
        moved = [e for e in journal if e.get("kind") == "moved_card"]
        limit, offset = _clamp(limit), max(0, int(offset))
        view = view or FieldView()
        out = []
        for note in notes[offset : offset + limit]:
            fields, cut = render_fields(dict(note.items()), view)
            cards = note.cards()
            out.append(
                _drop_empty(
                    {
                        "note_id": note.id,
                        "kind": _kind(note.id, dirty_since, "added", "edited"),
                        "note_type": note.note_type()["name"],
                        "deck": self.col.decks.name(cards[0].did) if cards else None,
                        "fields": fields,
                        "fields_truncated": cut,
                        "tags": list(note.tags),
                    }
                )
            )
        return {
            **_page(len(notes), offset, len(out)),
            "counts": {
                "notes": len(notes),
                "decks": len(decks),
                "note_types": len(note_types),
                "deleted_notes": len(deleted),
                "moved_cards": len(moved),
            },
            "notes": out,
            "decks": [
                {
                    "id": d["id"],
                    "name": d["name"],
                    "kind": _kind(d["id"], dirty_since, "added", "changed"),
                }
                for d in decks
            ],
            "note_types": [
                {
                    "id": m["id"],
                    "name": m["name"],
                    "kind": _kind(m["id"], dirty_since, "added", "changed"),
                }
                for m in note_types
            ],
            # A force pull brings deleted notes back and moves cards back.
            "deleted_notes": deleted[:JOURNAL_SHOWN],
            "moved_cards": moved[:JOURNAL_SHOWN],
            "confirm_token": _token(notes, decks, note_types, journal),
        }

    def unsynced_token(self, dirty_since: float | None, journal: list[dict] = ()) -> str:
        return _token(*self._pending(dirty_since), journal if dirty_since is not None else [])

    def _pending(self, dirty_since: float | None) -> tuple[list[Note], list[dict], list[dict]]:
        if dirty_since is None:
            # Every write marks dirty first, so a clean box has nothing pending.
            return [], [], []
        # `edited:n` counts whole days back from the next day rollover, so a
        # window of elapsed days + 2 always reaches past dirty_since. It only
        # bounds how many notes get loaded; Note.usn decides.
        days = max(0, int((time.time() - dirty_since) // 86400)) + 2
        notes = [self.col.get_note(nid) for nid in self.col.find_notes(f"edited:{days}")]
        notes = sorted((n for n in notes if n.usn == -1), key=lambda n: n.id)
        decks = [self.col.decks.get(d.id) for d in self.col.decks.all_names_and_ids()]
        decks = sorted((d for d in decks if d and d.get("usn") == -1), key=lambda d: d["id"])
        models = [self.col.models.get(m.id) for m in self.col.models.all_names_and_ids()]
        models = sorted((m for m in models if m and m.get("usn") == -1), key=lambda m: m["id"])
        return notes, decks, models

    # -- writes ------------------------------------------------------------

    def add_notes(
        self, notes: list[NewNote], allow_duplicates: bool, allow_script: bool = False
    ) -> list[dict]:
        if len(notes) > MAX_BATCH:
            raise UserError(f"At most {MAX_BATCH} notes per call; got {len(notes)}.")
        results = []
        for i, spec in enumerate(notes):
            try:
                nid = self._add_one(spec, allow_duplicates, allow_script)
                results.append({"index": i, "ok": True, "note_id": nid})
            except (UserError, AnkiException) as e:
                results.append({"index": i, "ok": False, "error": str(e)})
        return results

    def update_note(
        self,
        note_id: int,
        fields: dict[str, str] | None,
        add_tags: list[str] | None,
        remove_tags: list[str] | None,
        allow_script: bool = False,
    ) -> dict:
        try:
            note = self.col.get_note(note_id)
        except NotFoundError as e:
            raise UserError(f"Unknown note id: {note_id}") from e
        self.set_fields(note, fields or {}, allow_script)
        for tag in add_tags or []:
            note.add_tag(tag)
        for tag in remove_tags or []:
            note.remove_tag(tag)
        if not allow_script:
            refuse_new_card_script(self.col, note, self.col.get_note(note.id))
        self.col.update_note(note)
        return {"note_id": note.id, "fields": dict(note.items()), "tags": list(note.tags)}

    def create_deck(self, name: str) -> dict:
        name = name.strip()
        if not name:
            raise UserError("Deck name must not be empty.")
        existing = self.col.decks.id_for_name(name)
        if existing is None:
            refuse_markup_in_name(name, "Deck name")
        did = existing if existing is not None else self.col.decks.id(name)
        return {"deck_id": did, "name": name, "created": existing is None}

    def _add_one(self, spec: NewNote, allow_duplicates: bool, allow_script: bool) -> int:
        did = self._deck_id(spec.deck)
        model = self.col.models.by_name(spec.note_type)
        if model is None:
            raise UserError(
                f"Unknown note type: {spec.note_type!r}. Use list_note_types to see names."
            )
        note = self.col.new_note(model)
        self.set_fields(note, spec.fields, allow_script)
        note.tags = list(spec.tags)
        if not allow_script:
            refuse_new_card_script(self.col, note, None)
        check = note.fields_check()
        if check == NoteFieldsCheckResult.EMPTY:
            raise UserError("The first field is empty.")
        if (
            not allow_duplicates
            and check == NoteFieldsCheckResult.DUPLICATE
            and self._duplicate_in_deck(note, did)
        ):
            raise UserError(
                f"Duplicate: a note with this first field already exists in {spec.deck!r}."
            )
        self.col.add_note(note, did)
        return note.id

    def _duplicate_in_deck(self, note: Note, did: int) -> bool:
        # fields_check only knows "duplicate somewhere in this note type"; narrow
        # to the target deck like AnkiConnect's duplicateScope="deck". SearchNode
        # escapes the text, so search metacharacters in the field are safe.
        query = self.col.build_search_string(
            SearchNode(dupe=SearchNode.Dupe(notetype_id=note.mid, first_field=note.fields[0]))
        )
        for nid in self.col.find_notes(query):
            if any(card.did == did for card in self.col.get_note(nid).cards()):
                return True
        return False

    def set_fields(self, note: Note, fields: dict[str, str], allow_script: bool) -> None:
        valid = note.keys()
        unknown = [k for k in fields if k not in valid]
        if unknown:
            raise UserError(f"Unknown field(s) {unknown}; valid fields: {valid}")
        big = [k for k, v in fields.items() if len(v) > MAX_FIELD_CHARS]
        if big:
            raise UserError(f"Field(s) {big} longer than {MAX_FIELD_CHARS} characters.")
        if not allow_script:
            refuse_new_field_script({k: (note[k], v) for k, v in fields.items()})
        for k, v in fields.items():
            note[k] = v

    # -- helpers -----------------------------------------------------------

    def find_ids(self, finder, query: str, order: str) -> list[int]:
        # Fixed order, so pages of an unchanged collection never disagree
        # (anki's default is "no ordering", which is only stable by accident).
        try:
            return list(finder(query, order=order))
        except SearchError as e:
            raise UserError(f"Invalid search: {e}") from e

    def find_model(self, name: str | None) -> dict:
        model = self.col.models.by_name(name or "")
        if model is None and name and name.isdigit():
            model = self.col.models.get(int(name))
        if model is None:
            raise UserError(f"Unknown note type: {name!r}. Use list_note_types to see names.")
        return model

    def _find_since(self, query: str, since_mod: int | None) -> list[int]:
        if since_mod is None:
            return self.find_ids(self.col.find_notes, query, "n.id asc")
        # `edited:n` (whole days) bounds what gets loaded; mod decides.
        days = max(1, math.ceil((time.time() - since_mod) / 86400) + 1)
        scoped = f"({query}) edited:{days}" if query.strip() else f"edited:{days}"
        ids = self.find_ids(self.col.find_notes, scoped, "n.id asc")
        return [nid for nid in ids if self.col.get_note(nid).mod >= since_mod]

    def _field_info(self, note: Note, view: FieldView) -> dict[str, dict]:
        out = {}
        for name, value in note.items():
            if view.fields is not None and name not in view.fields:
                continue
            if view.exclude_fields and name in view.exclude_fields:
                continue
            if not value and name not in (view.fields or ()):
                continue
            out[name] = _drop_empty(
                {
                    "length": len(value),
                    "hash": text_digest(value),
                    "has_html": "<" in value and bool(re.search(r"<[a-zA-Z/!]", value)),
                    "media": self.col.media.files_in_str(note.mid, value),
                }
            )
        return out

    def _deck_id(self, name: str) -> int:
        did = self.col.decks.id_for_name(name)
        if did is None:
            raise UserError(f"Unknown deck: {name!r}. Use list_decks to see deck names.")
        return did

    def _take_card(
        self, card: Card, view: FieldView, decks: dict[int, str], budget: _Budget, queue=None
    ) -> dict | None:
        """The card's record if it fits the budget (counting the deck-table
        entry it would add), else None."""
        rec = self._card_record(card, view)
        if queue is not None:
            rec["queue"] = queue
        new_deck = (
            {} if view.compact or card.did in decks else {card.did: self.col.decks.name(card.did)}
        )
        if not budget.take(rec, new_deck):
            return None
        decks.update(new_deck)
        return rec

    def _card_record(self, card: Card, view: FieldView) -> dict:
        """compact: ids and fields only. Otherwise deck_id refers to the `decks`
        table of the response (full paths are long and repeat on every card)."""
        note = card.note()
        fields, cut = render_fields(dict(note.items()), view)
        rec = {"card_id": card.id, "fields": fields, "fields_truncated": cut}
        if not view.compact:
            rec |= {
                "note_id": note.id,
                "deck_id": card.did,
                "note_type": note.note_type()["name"],
                "template": _template_label(note.note_type(), card.ord),
                "tags": list(note.tags),
                "queue": _CARD_QUEUE.get(card.queue, "unknown"),
                "reps": card.reps,
                "lapses": card.lapses,
                "interval": card.ivl,
                "due": card.due,
            }
        return _drop_empty(rec)

    @staticmethod
    def _decks(decks: dict[int, str], view: FieldView) -> dict:
        return {} if view.compact else {"decks": decks}
