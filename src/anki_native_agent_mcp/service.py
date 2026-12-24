"""Owns the open collection. Every operation runs under one lock, so a full
download (which closes and reopens the collection) never races a request."""

import logging
import shutil
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from anki.collection import Collection

from . import batch, delete_move, media, schema
from .batch import NoteEdit
from .errors import SyncRefused, SyncUnavailable, UserError
from .media import MediaFile
from .notetypes import NewTemplate, NoteTypes
from .render import FieldView
from .store import NewNote, Store
from .sync import Syncer, quiesce_media

log = logging.getLogger(__name__)

MEDIA_SYNC_WAIT = 30.0
MEDIA_SYNC_BUSY_WAIT = 5.0


class AnkiService:
    def __init__(self, collection_path: Path, syncer: Syncer, auto_sync_after_seconds: int):
        self._path = collection_path
        self.syncer = syncer
        self._auto_after = auto_sync_after_seconds
        self._lock = threading.Lock()
        self._col: Collection | None = None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        with self._lock:
            fresh = not self._path.exists()
            self._path.parent.mkdir(parents=True, exist_ok=True)
            # A crash during a note type preview leaves a full copy behind.
            for leftover in self._path.parent.glob(".preview-*"):
                shutil.rmtree(leftover, ignore_errors=True)
            self._col = Collection(str(self._path))
            if not fresh:
                return
            log.info("no local collection; bootstrapping from AnkiWeb")
            self.syncer.clear_dirty()
            try:
                self.syncer.sync(self._col)
                if self._col.card_count() == 0:
                    raise RuntimeError(
                        "AnkiWeb collection is empty; refusing to start with an empty collection."
                    )
            except BaseException:
                # Never leave a half-bootstrapped collection behind: the next start
                # must bootstrap (and re-check) from scratch.
                self._discard_collection()
                raise
            # First media sync downloads every file; it runs in the background.
            self.syncer.start_media_sync(self._col)

    def _discard_collection(self) -> None:
        if self._col is not None and self._col.db:
            self._col.close()
        self._col = None
        for p in self._path.parent.glob(self._path.name + "*"):
            p.unlink()

    def close(self) -> None:
        with self._lock:
            if self._col is not None and self._col.db:
                quiesce_media(self._col)
                self._col.close()
            self._col = None

    # -- reads -------------------------------------------------------------

    def list_decks(self) -> dict:
        return self._read(lambda s: s.list_decks())

    def list_note_types(self) -> dict:
        return self._read(lambda s: s.list_note_types())

    def search_cards(
        self, query: str, limit: int, offset: int = 0, view: FieldView | None = None
    ) -> dict:
        return self._read(lambda s: s.search_cards(query, limit, offset, view))

    def search_notes(
        self,
        query: str,
        limit: int,
        offset: int = 0,
        view: FieldView | None = None,
        field_info: bool = False,
        since_mod: int | None = None,
    ) -> dict:
        return self._read(
            lambda s: s.search_notes(query, limit, offset, view, field_info, since_mod)
        )

    def get_note_type(self, name: str, include=None, max_response_chars: int = 0) -> dict:
        return self._read(lambda s: s.get_note_type(name, include, max_response_chars))

    def render_card(self, **kwargs) -> dict:
        return self._read(lambda s: s.render_card(**kwargs))

    def todays_queue(
        self, deck: str, limit: int, offset: int = 0, view: FieldView | None = None
    ) -> dict:
        return self._read(lambda s: s.todays_queue(deck, limit, offset, view))

    # -- writes ------------------------------------------------------------

    def add_notes(
        self, notes: list[NewNote], allow_duplicates: bool, allow_script: bool = False
    ) -> dict:
        def op(s: Store):
            res = s.add_notes(notes, allow_duplicates, allow_script)
            ids = [r["note_id"] for r in res if r["ok"]]
            log.info("WRITE add_notes decks=%s added=%s", sorted({n.deck for n in notes}), ids)
            return res

        return self._write(op)

    def update_note(
        self, note_id: int, fields, add_tags, remove_tags, allow_script: bool = False
    ) -> dict:
        def op(s: Store):
            res = s.update_note(note_id, fields, add_tags, remove_tags, allow_script)
            log.info("WRITE update_note note=%s fields=%s", note_id, sorted((fields or {}).keys()))
            return res

        return self._write(op)

    def update_notes(self, edits: list[NoteEdit], allow_script: bool = False) -> dict:
        def op(s: Store):
            res = batch.update_notes(s, edits, allow_script)
            log.info(
                "WRITE update_notes updated=%s",
                [r["note_id"] for r in res if r["status"] == "updated"],
            )
            return res

        return self._write(op)

    def find_replace(
        self,
        query: str,
        find: str,
        replace: str,
        fields: list[str] | None,
        match_case: bool,
        dry_run: bool,
        confirm_token: str | None,
        allow_script: bool = False,
    ) -> dict:
        args = (query, find, replace, fields, match_case)
        return self._confirmed(
            "find_replace",
            dry_run,
            confirm_token,
            lambda s: batch.find_replace_preview(s, *args, allow_script=allow_script),
            lambda s: batch.find_replace_apply(s, *args, confirm_token, allow_script=allow_script),
            lambda res: log.info("WRITE find_replace query=%r find=%r %s", query, find, res),
        )

    def delete_notes(
        self,
        note_ids: list[int] | None,
        query: str | None,
        allow_reviewed: bool,
        dry_run: bool,
        confirm_token: str | None,
    ) -> dict:
        args = (note_ids, query, allow_reviewed)
        return self._confirmed(
            "delete_notes",
            dry_run,
            confirm_token,
            lambda s: delete_move.delete_preview(s, *args),
            lambda s: delete_move.delete_apply(s, *args, confirm_token, self.syncer),
            lambda res: log.warning("WRITE delete_notes ids=%s query=%r %s", note_ids, query, res),
            online_only=True,
        )

    def move_cards(
        self,
        card_ids: list[int] | None,
        query: str | None,
        deck: str,
        create_deck: bool,
        dry_run: bool,
        confirm_token: str | None,
    ) -> dict:
        args = (card_ids, query, deck, create_deck)
        return self._confirmed(
            "move_cards",
            dry_run,
            confirm_token,
            lambda s: delete_move.move_preview(s, *args),
            lambda s: delete_move.move_apply(s, *args, confirm_token, self.syncer),
            lambda res: log.info(
                "WRITE move_cards ids=%s query=%r deck=%r %s", card_ids, query, deck, res
            ),
            online_only=True,
        )

    def _confirmed(
        self, tool, dry_run, confirm_token, preview, apply, log_write, online_only=False
    ) -> dict:
        """The two-step flow of a bulk or risky write: dry_run=true previews
        (a read, synced first so its token is computed on what the real call
        will see); the real call needs that preview's confirm_token, which
        `apply` checks against the state it finds."""
        if dry_run:
            return self._read(preview, always_sync=True)
        if not confirm_token:
            raise UserError(f"Call {tool} with dry_run=true first and pass its confirm_token.")

        def op(s: Store):
            res = apply(s)
            log_write(res)
            return res

        return self._write(op, online_only=online_only)

    # -- schema changes (full upload) -------------------------------------

    def restructure_note_type(
        self,
        name: str,
        ops: list,
        dry_run: bool,
        confirm_token: str | None,
        allow_script: bool,
        allow_card_loss: bool,
        allow_data_loss: bool,
    ) -> dict:
        return self._schema_write(
            f"restructure_note_type {name!r}",
            lambda s: schema.restructure_preview(
                s, name, ops, allow_script, allow_card_loss, allow_data_loss
            ),
            lambda s: schema.restructure_apply(s, name, ops, allow_script),
            dry_run,
            confirm_token,
        )

    def change_note_type(
        self,
        note_ids: list[int] | None,
        query: str | None,
        to_note_type: str,
        field_map: dict | None,
        template_map: dict | None,
        dry_run: bool,
        confirm_token: str | None,
        allow_script: bool,
        allow_card_loss: bool,
        allow_data_loss: bool,
    ) -> dict:
        args = (note_ids, query, to_note_type, field_map, template_map)
        return self._schema_write(
            f"change_note_type to {to_note_type!r}",
            lambda s: schema.change_preview(
                s, *args, allow_script, allow_card_loss, allow_data_loss
            ),
            lambda s: schema.change_apply(s, *args),
            dry_run,
            confirm_token,
        )

    def _schema_write(
        self,
        what: str,
        preview: Callable[[Store], dict],
        apply: Callable[[Store], dict],
        dry_run: bool,
        confirm_token: str | None,
    ) -> dict:
        """The one path that full-uploads: normal sync (must succeed), measure
        on a copy, check the token, backup, check AnkiWeb has not moved, mark
        pending_upload, apply, full upload. If the upload fails, the change is
        rolled back (full download of AnkiWeb's unchanged collection) rather
        than retried later over whatever AnkiWeb has by then."""
        with self._lock:
            try:
                return self._schema_write_locked(what, preview, apply, dry_run, confirm_token)
            finally:
                # The preview's snapshot stops media sync; restart it.
                if self._col is not None and self._col.db:
                    self.syncer.resume_media_sync(self._col)

    def _schema_write_locked(self, what, preview, apply, dry_run, confirm_token) -> dict:
        col = self._require_col()
        try:
            # Also rolls back an earlier unfinished change (pending_upload).
            self.syncer.sync(col)
        except (SyncUnavailable, SyncRefused) as e:
            raise UserError(
                f"This change needs a successful normal sync first, and it failed: {e}"
            ) from e
        mod_after_sync = self._require_col().mod
        measured = preview(Store(self._require_col()))
        if dry_run:
            return {"result": measured, "sync": "synced"}
        if not confirm_token:
            raise UserError("Call with dry_run=true first and pass its confirm_token.")
        if confirm_token != measured["confirm_token"]:
            raise UserError(
                "confirm_token does not match: the note type, the notes or the outcome "
                "changed since the preview (possibly on another device). Call with "
                "dry_run=true again and show the person the new preview."
            )
        if measured.get("error"):
            raise UserError(measured["error"])
        col = self._require_col()
        if col.card_count() == 0:
            raise UserError("The collection is empty; refusing to upload it over AnkiWeb.")
        # Right after a clean sync, this is a copy of AnkiWeb as it is now.
        backup, _ = self.syncer.backup(col)
        try:
            self.syncer.require_no_remote_changes(col, mod_after_sync)
        except (SyncUnavailable, SyncRefused) as e:
            raise UserError(str(e)) from e
        was_dirty, mod_before = self.syncer.dirty, col.mod
        self.syncer.mark_dirty()
        self.syncer.mark_pending_upload(what)
        try:
            result = apply(Store(col))
            state = result.pop("_state")
        except BaseException:
            if not col.schema_changed():
                self.syncer.clear_pending_upload()
                if not was_dirty and col.mod == mod_before:
                    self.syncer.unmark_dirty()
            raise
        log.warning("WRITE %s applied %s; full upload", what, result)
        out = {
            **result,
            "backup": str(backup) if backup else None,
            "warning": schema.FULL_UPLOAD_WARNING,
        }
        try:
            self.syncer.full_upload(self._require_col())
        except Exception as e:  # noqa: BLE001 - every failure takes the rollback path
            log.error("full upload failed for %s: %s; rolling back", what, e)
            try:
                self.syncer.rollback_upload(self._require_col())
                if schema.state_holds(self._require_col(), state):
                    # The upload reached AnkiWeb; only its confirmation was lost.
                    return {
                        "result": out | {"uploaded": True, "note": f"confirmation lost ({e})"},
                        "sync": "full_upload",
                    }
                rolled = "rolled back: this server now has AnkiWeb's collection again"
            except Exception as e2:  # noqa: BLE001
                log.error("rollback after failed upload failed: %s", e2)
                rolled = (
                    f"rollback failed too ({e2}); the next sync discards the change. Until "
                    "then writes run only while AnkiWeb is reachable"
                )
            return {
                "result": {
                    "uploaded": False,
                    "error": f"Full upload failed ({e}); the change was not kept, {rolled}. "
                    "AnkiWeb and the other devices are unchanged. Run the preview again "
                    "to retry.",
                    "backup": out["backup"],
                },
                "sync": "failed",
            }
        return {"result": out | {"uploaded": True}, "sync": "full_upload"}

    def create_deck(self, name: str) -> dict:
        def op(s: Store):
            res = s.create_deck(name)
            log.info("WRITE create_deck name=%r created=%s", name, res["created"])
            return res

        return self._write(op)

    def create_note_type(
        self,
        name: str,
        fields: list[str],
        templates: list[NewTemplate],
        kind: str,
        css: str | None,
        sort_field: str | None,
        allow_script: bool,
    ) -> dict:
        def op(s: Store):
            res = NoteTypes(s).create(name, fields, templates, kind, css, sort_field, allow_script)
            log.info("WRITE create_note_type name=%r id=%s", name, res["id"])
            return res

        return self._write(op)

    def update_note_type(
        self, name: str, ops: list, dry_run: bool, confirm_token: str | None, allow_script: bool
    ) -> dict:
        # The preview works on a copy of the collection.
        return self._confirmed(
            "update_note_type",
            dry_run,
            confirm_token,
            lambda s: NoteTypes(s).preview(name, ops, allow_script),
            lambda s: NoteTypes(s).update(name, ops, confirm_token, allow_script),
            lambda res: log.info(
                "WRITE update_note_type name=%r ops=%s cards_created=%s",
                name,
                [o.op for o in ops],
                res["cards_created"],
            ),
        )

    def sync_now(self) -> dict:
        with self._lock:
            col = self._require_col()
            res = self.syncer.sync(col)
            self.syncer.start_media_sync(self._require_col())
            return {**res, "media": self.syncer.media_status(self._require_col())}

    # -- media -------------------------------------------------------------

    def store_media(self, files: list[MediaFile], allow_script: bool) -> dict:
        if self.syncer.sync_media:
            # A name AnkiWeb has but this server has not downloaded yet would
            # pass the overwrite check, and the next media sync would replace
            # the stored bytes with AnkiWeb's. Checked before _write, so a
            # refusal does not mark the collection dirty.
            with self._lock:
                col = self._require_col()
                running = self.syncer.media_status(col).startswith("syncing")
                # A run already going is likely long (the first download):
                # do not hold the lock for the full wait.
                wait = MEDIA_SYNC_BUSY_WAIT if running else MEDIA_SYNC_WAIT
                status = self.syncer.finish_media_sync(col, wait)
            if status != "synced":
                raise UserError(
                    f"Media is not in sync with AnkiWeb yet ({status}); storing now "
                    "could clash with a file another device added. Nothing was "
                    "stored. Try again later (the first media sync downloads every "
                    "file and can take a while)."
                )

        def op(s: Store):
            res = media.store(s.col, files, allow_script)
            log.info(
                "WRITE store_media %s",
                [(r["filename"], r.get("status", "error")) for r in res],
            )
            return res

        return self._write(op, report_media=True)

    def list_media(self, pattern: str, limit: int, offset: int) -> dict:
        return self._read(
            lambda s: media.list_files(s.col, pattern, limit, offset), report_media=True
        )

    def get_media(self, filename: str, max_chars: int, include_audio: bool = False) -> dict:
        return self._read(
            lambda s: media.get(s, filename, max_chars, include_audio), report_media=True
        )

    # -- unsynced changes / force pull -------------------------------------

    def unsynced_changes(self, limit: int, offset: int = 0, view: FieldView | None = None) -> dict:
        with self._lock:
            col = self._require_col()
            # Always try: a normal sync that succeeds means there is nothing to lose.
            try:
                status = self.syncer.sync(col)["outcome"]
            except (SyncUnavailable, SyncRefused) as e:
                status = f"failed: {e}"
            store = Store(self._require_col())
            result = store.unsynced_changes(
                self.syncer.dirty_since(), limit, offset, view, self.syncer.journal()
            )
            if self.syncer.pending_upload():
                result["pending_upload"] = self.syncer.pending_upload()
            return {"result": result, "sync": status}

    def force_pull(self, confirm_token: str) -> dict:
        with self._lock:
            col = self._require_col()
            store = Store(col)
            current = store.unsynced_changes(
                self.syncer.dirty_since(), limit=1, journal=self.syncer.journal()
            )
            if confirm_token != current["confirm_token"]:
                raise UserError(
                    "confirm_token does not match the current unsynced changes (something "
                    "was written since the preview). Call unsynced_changes again and pass "
                    "the new token."
                )
            log.warning("WRITE force_pull discarding %s", current["counts"])
            res = self.syncer.force_pull(col)
            self.syncer.resume_media_sync(col)
            return {**res, "discarded": current["counts"]}

    # -- internals ---------------------------------------------------------

    def _require_col(self) -> Collection:
        if self._col is None:
            raise RuntimeError("collection is not open")
        if not self._col.db:
            # A preview closes and reopens the collection; if that reopen
            # failed, try again rather than stay dead until a restart.
            self._col.reopen()
        return self._col

    def _read(
        self, op: Callable[[Store], Any], always_sync: bool = False, report_media: bool = False
    ) -> dict:
        """always_sync: previews of a write sync first even inside the auto-sync
        window, so the token is computed on what the write will see."""
        with self._lock:
            col = self._require_col()
            since = self.syncer.seconds_since_success()
            if not always_sync and since is not None and since < self._auto_after:
                status = f"skipped (last sync {int(since)}s ago)"
            else:
                try:
                    status = self.syncer.sync(col)["outcome"]
                    self.syncer.start_media_sync(self._require_col())
                except (SyncUnavailable, SyncRefused) as e:
                    status = f"failed: {e}; data may be stale"
            out = {"result": op(Store(self._require_col())), "sync": status}
            self.syncer.resume_media_sync(self._require_col())
            if report_media:
                out["media"] = self.syncer.media_status(self._require_col())
            return out

    def _write(
        self, op: Callable[[Store], Any], report_media: bool = False, online_only: bool = False
    ) -> dict:
        """online_only: refuse unless the pre-write sync succeeded (deletes and
        moves: a pending card change is overridden by any later edit of that
        card on another device, last writer wins)."""
        with self._lock:
            # While an unfinished schema change awaits its rollback, a local
            # write would be discarded by that rollback. Read under the lock.
            online_only = online_only or self.syncer.pending_upload() is not None
            col = self._require_col()
            try:
                self.syncer.sync(col)
            except SyncUnavailable as e:
                if online_only:
                    raise UserError(
                        f"AnkiWeb is unreachable ({e}); this change only runs while the "
                        "server can sync it right away. Nothing was changed; try again later."
                    ) from e
                log.warning("pre-write sync failed, writing locally: %s", e)
            # SyncRefused propagates: nothing applied.
            col = self._require_col()
            self.syncer.auto_backup(col)
            was_dirty, mod_before = self.syncer.dirty, col.mod
            self.syncer.mark_dirty()
            try:
                result = op(Store(self._require_col()))
            except BaseException:
                # A refused call (bad field, stale token) that changed nothing
                # must not leave the flag that blocks a later full download.
                # Marked before the change, so a crash mid-write keeps it.
                col = self._require_col()
                if not was_dirty and col.mod == mod_before:
                    self.syncer.unmark_dirty()
                self.syncer.resume_media_sync(col)
                raise
            try:
                status = self.syncer.sync(self._require_col())["outcome"]
                self.syncer.start_media_sync(self._require_col())
            except (SyncUnavailable, SyncRefused) as e:
                status = f"pending: {e}"
            self.syncer.resume_media_sync(self._require_col())
            out = {"result": result, "sync": status}
            if report_media:
                out["media"] = self.syncer.media_status(self._require_col())
            return out
