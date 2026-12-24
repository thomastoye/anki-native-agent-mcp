"""delete_notes and move_cards: preview, then apply with a confirm token.

Both sync normally, so they reach every device within the same call, and
they only run when the pre-write sync succeeded (AnkiService._write
online_only). Deleted notes are exported to their own .apkg first.
Deletions and moves are journaled (Syncer.record) until a sync succeeds, so
unsynced_changes can show what a force pull would bring back.
"""

import secrets
import time
from pathlib import Path

from anki.cards import Card
from anki.collection import ExportAnkiPackageOptions, NoteIdsLimit
from anki.errors import AnkiException, NotFoundError

from .errors import UserError
from .render import refuse_markup_in_name, strip_html
from .store import Store, note_hash
from .tokens import digest

MAX_DELETE = 100
KEEP_DELETED_DAYS = 90
MAX_MOVE = 500
SAMPLES = 5
FIRST_FIELD_CHARS = 80


def _ids_or_query(ids, query, what: str) -> None:
    if (ids is None) == (query is None or not query.strip()):
        raise UserError(f"Give exactly one of {what}_ids or query.")


def first_field(note) -> str:
    text = strip_html(note.fields[0]) if note.fields else ""
    return text if len(text) <= FIRST_FIELD_CHARS else text[:FIRST_FIELD_CHARS] + "…"


def _hash(rows) -> str:
    return digest(rows)


def was_reviewed(col, card: Card) -> bool:
    # The review log too: Forget with reset counts leaves a new card with
    # reps 0 that still has history.
    return card.reps > 0 or card.type != 0 or len(col.card_stats_data(card.id).revlog) > 0


def _home_deck(col, card: Card) -> str:
    return col.decks.name(card.odid or card.did)


def card_state(c: Card) -> list:
    # Content only: usn and mod change when a sync uploads the card.
    return [c.id, c.did, c.odid, c.type, c.queue, c.due, c.ivl, c.reps, c.flags]


# -- delete ------------------------------------------------------------------


def _delete_plan(store: Store, note_ids, query) -> list:
    _ids_or_query(note_ids, query, "note")
    col = store.col
    if note_ids is not None:
        ids = list(dict.fromkeys(note_ids))
        if not ids:
            raise UserError("note_ids is empty.")
    else:
        ids = store.find_ids(col.find_notes, query, "n.id asc")
    if len(ids) > MAX_DELETE:
        raise UserError(
            f"{len(ids)} notes; at most {MAX_DELETE} per call. Narrow the query or split it."
        )
    notes, missing = [], []
    for nid in ids:
        try:
            notes.append(col.get_note(nid))
        except NotFoundError:
            missing.append(nid)
    if missing:
        raise UserError(f"Unknown note id(s): {missing}")
    if not notes:
        raise UserError("No notes match; nothing to delete.")
    return notes


def _delete_summary(store: Store, notes, allow_reviewed: bool) -> dict:
    col = store.col
    decks: dict[str, int] = {}
    cards = reviewed_cards = 0
    reviewed_notes = []
    for n in notes:
        cs = n.cards()
        cards += len(cs)
        rc = sum(1 for c in cs if was_reviewed(col, c))
        reviewed_cards += rc
        if rc:
            reviewed_notes.append(n.id)
        for name in sorted({_home_deck(col, c) for c in cs}):
            decks[name] = decks.get(name, 0) + 1
    rows = [[n.id, n.mid, note_hash(n), [card_state(c) for c in n.cards()]] for n in notes]
    return {
        "notes": len(notes),
        "cards": cards,
        "decks": decks,
        "reviewed_cards": reviewed_cards,
        "reviewed_notes": len(reviewed_notes),
        "samples": [
            {"note_id": n.id, "note_type": n.note_type()["name"], "first_field": first_field(n)}
            for n in notes[:SAMPLES]
        ],
        "confirm_token": _hash(["delete", rows, allow_reviewed]),
        "_reviewed_ids": reviewed_notes,
    }


def delete_preview(store: Store, note_ids, query, allow_reviewed: bool) -> dict:
    out = _delete_summary(store, _delete_plan(store, note_ids, query), allow_reviewed)
    reviewed = out.pop("_reviewed_ids")
    if reviewed and not allow_reviewed:
        out["error"] = (
            f"{len(reviewed)} note(s) have review history (e.g. {reviewed[:5]}); deleting "
            "them loses the scheduling the person built up. Only with the person's "
            "explicit agreement: preview again with allow_reviewed=true."
        )
    return out


def delete_apply(
    store: Store, note_ids, query, allow_reviewed: bool, confirm_token: str, syncer
) -> dict:
    notes = _delete_plan(store, note_ids, query)
    summary = _delete_summary(store, notes, allow_reviewed)
    if confirm_token != summary["confirm_token"]:
        raise UserError(
            "confirm_token does not match: the notes changed since the preview, or the "
            "arguments differ. Call delete_notes with dry_run=true again."
        )
    if summary["_reviewed_ids"] and not allow_reviewed:
        raise UserError("Some notes have review history; see the preview.")
    col = store.col
    backup = _export(col, [n.id for n in notes], Path(syncer.deleted_dir))
    size = syncer.record(
        [
            {
                "kind": "deleted_note",
                "note_id": n.id,
                "note_type": n.note_type()["name"],
                "first_field": first_field(n),
                "decks": sorted({_home_deck(col, c) for c in n.cards()}),
            }
            for n in notes
        ]
    )
    try:
        res = col.remove_notes([n.id for n in notes])
    except BaseException:
        syncer.drop_since(size)
        raise
    return {"deleted_notes": len(notes), "deleted_cards": res.count, "backup": str(backup)}


def _export(col, note_ids: list[int], folder: Path) -> Path:
    """The notes with their cards and scheduling, as an .apkg that Anki
    desktop can import to bring them back. One unique file per call; Anki's
    own backups are thinned and named by the second, so they can lose it."""
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = folder / f"deleted-{stamp}-{secrets.token_hex(4)}.apkg"
    try:
        col.export_anki_package(
            out_path=str(path),
            options=ExportAnkiPackageOptions(
                with_scheduling=True, with_deck_configs=False, with_media=False, legacy=False
            ),
            limit=NoteIdsLimit(note_ids),
        )
    except (AnkiException, OSError) as e:
        raise UserError(f"Could not write the backup of these notes ({e}); nothing deleted.") from e
    if not path.is_file() or path.stat().st_size == 0:
        raise UserError("The backup of these notes is missing; nothing deleted.")
    _prune(folder, keep=path)
    return path


def _prune(folder: Path, keep: Path) -> None:
    """Delete backups older than KEEP_DELETED_DAYS (they hold personal data
    and are never needed by the server itself). Best effort."""
    cutoff = time.time() - KEEP_DELETED_DAYS * 86400
    for old in folder.glob("deleted-*.apkg"):
        try:
            if old != keep and old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            pass


# -- move --------------------------------------------------------------------


def _move_plan(store: Store, card_ids, query, deck: str, create_deck: bool) -> dict:
    _ids_or_query(card_ids, query, "card")
    col = store.col
    name = (deck or "").strip()
    if not name:
        raise UserError("deck must not be empty.")
    did = col.decks.id_for_name(name)
    if did is None and not create_deck:
        raise UserError(
            f"Unknown deck: {name!r}. Use list_decks, or pass create_deck=true to create it."
        )
    if did is None:
        refuse_markup_in_name(name, "Deck name")
    parts = name.split("::")
    for i in range(1, len(parts) + 1):
        prefix = "::".join(parts[:i])
        pid = col.decks.id_for_name(prefix)
        if pid is not None and col.decks.is_filtered(pid):
            raise UserError(
                f"{prefix!r} is a filtered deck; cards cannot be moved into it or under it."
            )
    if card_ids is not None:
        ids = list(dict.fromkeys(card_ids))
        if not ids:
            raise UserError("card_ids is empty.")
    else:
        ids = store.find_ids(col.find_cards, query, "c.id asc")
    if len(ids) > MAX_MOVE:
        raise UserError(f"{len(ids)} cards; at most {MAX_MOVE} per call. Narrow the query.")
    cards, missing = [], []
    for cid in ids:
        try:
            cards.append(col.get_card(cid))
        except NotFoundError:
            missing.append(cid)
    if missing:
        raise UserError(f"Unknown card id(s): {missing}")
    if not cards:
        raise UserError("No cards match; nothing to move.")
    filtered = [c.id for c in cards if c.odid]
    if filtered:
        raise UserError(
            f"{len(filtered)} card(s) are in a filtered deck (e.g. {filtered[:5]}). Empty "
            "that filtered deck in Anki first (it returns them to their home deck)."
        )
    to_move = [c for c in cards if c.did != did]
    return {"name": name, "did": did, "cards": cards, "to_move": to_move}


def _move_summary(store: Store, plan: dict) -> dict:
    col = store.col
    from_decks: dict[str, int] = {}
    for c in plan["to_move"]:
        n = col.decks.name(c.did)
        from_decks[n] = from_decks.get(n, 0) + 1
    rows = [card_state(c) for c in plan["to_move"]]
    samples = []
    for c in plan["to_move"][:SAMPLES]:
        samples.append(
            {"card_id": c.id, "first_field": first_field(c.note()), "from": col.decks.name(c.did)}
        )
    out = {
        "deck": plan["name"],
        "cards_matched": len(plan["cards"]),
        "cards_to_move": len(plan["to_move"]),
        "already_there": len(plan["cards"]) - len(plan["to_move"]),
        "from_decks": from_decks,
        "samples": samples,
        "confirm_token": _hash(["move", plan["name"], plan["did"], rows]),
    }
    if plan["did"] is None:
        out["creates_deck"] = True
    return out


def move_preview(store: Store, card_ids, query, deck: str, create_deck: bool) -> dict:
    return _move_summary(store, _move_plan(store, card_ids, query, deck, create_deck))


def move_apply(
    store: Store, card_ids, query, deck: str, create_deck: bool, confirm_token: str, syncer
) -> dict:
    plan = _move_plan(store, card_ids, query, deck, create_deck)
    if confirm_token != _move_summary(store, plan)["confirm_token"]:
        raise UserError(
            "confirm_token does not match: the cards changed since the preview, or the "
            "arguments differ. Call move_cards with dry_run=true again."
        )
    col = store.col
    if not plan["to_move"]:
        return {"moved_cards": 0, "deck": plan["name"]}
    try:
        did = plan["did"] if plan["did"] is not None else col.decks.id(plan["name"])
    except AnkiException as e:
        raise UserError(f"Could not create deck {plan['name']!r}: {e}") from e
    size = syncer.record(
        [
            {
                "kind": "moved_card",
                "card_id": c.id,
                "first_field": first_field(c.note()),
                "from": col.decks.name(c.did),
                "to": plan["name"],
            }
            for c in plan["to_move"]
        ]
    )
    try:
        col.set_deck([c.id for c in plan["to_move"]], did)
    except BaseException:
        syncer.drop_since(size)
        raise
    return {"moved_cards": len(plan["to_move"]), "deck": plan["name"], "deck_id": did}
