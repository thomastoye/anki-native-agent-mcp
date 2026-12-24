"""AnkiWeb sync with a mirror policy: AnkiWeb is the source of truth.

- Normal syncs merge both ways (anki does this inside sync_collection).
- Full upload: only from the schema tools (restructure_note_type,
  change_note_type), after a dry run and a confirm token; never on its own.
- Full download / ambiguous full sync: only when nothing local is unsynced
  (our persisted dirty flag), otherwise refuse and leave it to the user.
- Force pull: the user's explicit way out of that refusal; backs up, then
  replaces the local collection with AnkiWeb's.
- Media: synced in the background after successful collection syncs (two-way;
  the first run downloads every media file). It must be stopped before
  anything closes the collection (quiesce_media).
"""

import json
import logging
import os
import shutil
import time
import weakref
from collections.abc import Callable
from pathlib import Path

from anki.collection import Collection
from anki.errors import AnkiException, BackendError, NetworkError, SyncError
from anki.sync import SyncAuth
from anki.sync_pb2 import SyncCollectionResponse

from .config import validate_endpoint
from .errors import SyncRefused, SyncUnavailable

log = logging.getLogger(__name__)

_FULL_DOWNLOADABLE = {SyncCollectionResponse.FULL_SYNC, SyncCollectionResponse.FULL_DOWNLOAD}


class Syncer:
    def __init__(
        self,
        state_dir: Path,
        hkey: str,
        endpoint: str | None,
        clock: Callable[[], float] = time.monotonic,
        sync_media: bool = True,
        auto_backup_keep: int = 10,
    ):
        self._dirty_file = state_dir / "dirty"
        # Deletions and card moves not yet on AnkiWeb: Anki keeps no queryable
        # record of them (graves need SQL), so unsynced_changes reads this.
        self._journal_file = state_dir / "unsynced.jsonl"
        # One .apkg per delete_notes call, never thinned or overwritten.
        self.deleted_dir = state_dir / "deleted"
        # A schema change applied locally whose full upload has not finished.
        self._pending_upload_file = state_dir / "pending_upload"
        self._backup_dir = state_dir / "backups"
        # Before writes, at most every 30 min (Anki's minimum interval); only
        # the newest auto_backup_keep are kept. Apart from the force-pull and
        # schema-change backups, which are never thinned here.
        self._auto_backup_dir = self._backup_dir / "auto"
        self.auto_backup_keep = auto_backup_keep
        self._hkey = hkey
        self.endpoint = validate_endpoint(endpoint) if endpoint is not None else None
        self._clock = clock
        self._last_success: float | None = None
        self.sync_media = sync_media
        # not started | syncing | synced | interrupted | failed: …
        self._media_state = "not started"
        self._media_unreported: str | None = None
        state_dir.mkdir(parents=True, exist_ok=True)

    @property
    def dirty(self) -> bool:
        return self._dirty_file.exists()

    def mark_dirty(self) -> None:
        # Create, never refresh: the file records when the box first diverged
        # from AnkiWeb, which bounds the search for unsynced notes. The time is
        # written into the file; an mtime would move on a copy or restore.
        if not self._dirty_file.exists():
            _durable_write(self._dirty_file, repr(time.time()))

    def dirty_since(self) -> float | None:
        """Wall-clock time (epoch seconds) of the first unsynced write, or None if clean."""
        try:
            text = self._dirty_file.read_text().strip()
        except FileNotFoundError:
            return None
        try:
            return float(text)
        except ValueError:  # flag from before the time was written
            return self._dirty_file.stat().st_mtime

    def unmark_dirty(self) -> None:
        """A write that failed without changing anything: undo its mark_dirty
        (only when the flag was not set before it)."""
        self._dirty_file.unlink(missing_ok=True)

    def auto_backup(self, col: Collection) -> None:
        """Best effort: a failed backup never blocks the write."""
        if self.auto_backup_keep <= 0:
            return
        try:
            self._auto_backup_dir.mkdir(parents=True, exist_ok=True)
            col.create_backup(
                backup_folder=str(self._auto_backup_dir), force=False, wait_for_completion=True
            )
            files = sorted(self._auto_backup_dir.glob("*.colpkg"), key=lambda p: p.stat().st_mtime)
            for old in files[: -self.auto_backup_keep]:
                old.unlink(missing_ok=True)
        except (AnkiException, OSError) as e:
            log.warning("automatic backup failed: %s", e)

    def clear_dirty(self) -> None:
        """Only for a fresh bootstrap: with no local collection there is nothing to lose."""
        # Journal first: a crash in between must not leave an old journal
        # that the next mark_dirty would bring back.
        self._journal_file.unlink(missing_ok=True)
        self._dirty_file.unlink(missing_ok=True)

    def record(self, entries: list[dict]) -> int:
        """Journal note deletions / card moves for unsynced_changes until a sync
        succeeds. Returns the previous size, for drop_since if the op fails."""
        with self._journal_file.open("a+b") as fh:
            size = fh.tell()
            if size:
                fh.seek(size - 1)
                if fh.read(1) != b"\n":  # a torn line from a crash
                    fh.write(b"\n")
                    size += 1
            for e in entries:
                fh.write((json.dumps(e, ensure_ascii=False) + "\n").encode())
            fh.flush()
            os.fsync(fh.fileno())
        return size

    def drop_since(self, size: int) -> None:
        """Remove what record() added (the op it journaled failed)."""
        with self._journal_file.open("r+b") as fh:
            fh.truncate(size)

    def journal(self) -> list[dict]:
        try:
            lines = self._journal_file.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        out = []
        for line in lines:
            try:
                out.append(json.loads(line))
            except ValueError:  # a torn last line after a crash
                continue
        return out

    def seconds_since_success(self) -> float | None:
        if self._last_success is None:
            return None
        return self._clock() - self._last_success

    def sync(self, col: Collection) -> dict:
        auth = self._auth()
        try:
            out = col.sync_collection(auth, False)
        except (NetworkError, SyncError) as e:
            raise SyncUnavailable(f"AnkiWeb sync failed: {e}") from e
        auth = self._follow_redirect(out.new_endpoint)

        outcome = "synced"
        if out.required == SyncCollectionResponse.FULL_UPLOAD:
            raise SyncRefused(
                "AnkiWeb asks for a full upload (it has no collection or a reset one). "
                "This server never uploads a full collection; resolve it from Anki desktop."
            )
        if out.required in _FULL_DOWNLOADABLE:
            pending = self.pending_upload()
            if pending is not None:
                # A schema change whose full upload did not finish (failure or
                # crash). Never retry it blind: AnkiWeb may have moved on. Roll
                # back to AnkiWeb's collection; the person re-runs the tool.
                log.warning("discarding %s: its full upload did not finish", pending)
                self._full_download(col, auth)
                self._succeeded()
                return {
                    "outcome": f"full_download (discarded unfinished change: {pending})",
                    "server_message": out.server_message,
                }
            if self.dirty:
                raise SyncRefused(
                    "AnkiWeb requires a full sync (e.g. a note type changed on another "
                    "device), but this server has unsynced changes that a full download "
                    "would discard. Call unsynced_changes to see them; re-create the ones "
                    "that matter elsewhere, then call sync_force_pull to discard them and "
                    "download AnkiWeb's collection."
                )
            log.warning("full sync required; downloading collection from AnkiWeb")
            self._full_download(col, auth)
            outcome = "full_download"

        self._succeeded()
        return {"outcome": outcome, "server_message": out.server_message}

    # -- media -----------------------------------------------------------------

    def start_media_sync(self, col: Collection) -> None:
        """Start a background media sync unless one is running. Cheap when
        nothing changed (Anki checks the folder's mtime first)."""
        if not self.sync_media or self._poll_media(col):
            return
        _INTERRUPTED.discard(col)
        try:
            col.sync_media(self._auth())
            self._media_state = "syncing"
        except (AnkiException, NetworkError, SyncError) as e:
            self._media_failed(e)

    def resume_media_sync(self, col: Collection) -> None:
        """Restart a media sync that quiesce_media aborted (preview, full
        download, force pull)."""
        if col in _INTERRUPTED:
            self.start_media_sync(col)

    def finish_media_sync(self, col: Collection, timeout: float) -> str:
        """Run a media sync to completion (or until timeout); its status."""
        self.start_media_sync(col)
        deadline = time.monotonic() + timeout
        while self._poll_media(col) and time.monotonic() < deadline:
            time.sleep(0.05)
        return self.media_status(col)

    def media_status(self, col: Collection) -> str:
        """syncing | synced | interrupted | failed: … | not started | off. A
        failure of a run that was replaced before anyone saw it is appended
        once, as "(previous run failed: …)"."""
        if not self.sync_media:
            return "off"
        state = "syncing" if self._poll_media(col) else self._media_state
        if self._media_unreported and self._media_unreported != state:
            state = f"{state} (previous run {self._media_unreported})"
        self._media_unreported = None
        return state

    def _poll_media(self, col: Collection) -> bool:
        lost = _LOST_ERRORS.pop(col, None)
        if lost is not None:
            self._media_failed(lost)
        # A background failure is raised once, by the next status call.
        try:
            active = col.media_sync_status().active
        except (AnkiException, NetworkError, SyncError) as e:
            self._media_failed(e)
            return False
        if not active and self._media_state == "syncing":
            # "synced" only for a run seen to end without an error.
            self._media_state = "interrupted" if col in _INTERRUPTED else "synced"
        return active

    def _media_failed(self, e: Exception | str) -> None:
        msg = e if isinstance(e, str) else str(e) or type(e).__name__
        self._media_state = f"failed: {msg}"
        self._media_unreported = self._media_state

    def force_pull(self, col: Collection) -> dict:
        """Replace the local collection with AnkiWeb's, discarding unsynced changes.

        No merge first: on a collection that could still sync normally, that
        would upload the very changes the caller asked to discard."""
        # sync_status is a cheap meta call that carries AnkiWeb's shard redirect;
        # it does not prove reachability. A download that fails leaves the local
        # collection as it was (anki swaps the file in only on success).
        try:
            status = col.sync_status(self._auth())
        except (NetworkError, SyncError) as e:
            raise SyncUnavailable(f"AnkiWeb sync failed: {e}") from e
        auth = self._follow_redirect(status.new_endpoint)
        quiesce_media(col)
        backup, reused = self.backup(col)
        log.warning("force pull: discarding unsynced changes (backup: %s)", backup)
        self._full_download(col, auth)
        self._succeeded()
        result: dict = {"outcome": "full_download", "backup": str(backup) if backup else None}
        if reused:
            result["backup_reused"] = True  # nothing changed since that backup was written
        if col.card_count() == 0:
            log.error("force pull downloaded an empty collection; backup at %s", backup)
            result["warning"] = "AnkiWeb's collection is empty; restore from the backup if needed."
        return result

    # -- internals ---------------------------------------------------------

    def _auth(self) -> SyncAuth:
        return SyncAuth(hkey=self._hkey, endpoint=self.endpoint)

    def _follow_redirect(self, new_endpoint: str) -> SyncAuth:
        if new_endpoint:
            # AnkiWeb shards users; follow its redirect for the rest of this process.
            try:
                self.endpoint = validate_endpoint(new_endpoint)
            except ValueError as exc:
                raise SyncUnavailable("Refused unsafe sync endpoint") from exc
        return self._auth()

    # -- full upload (schema tools only) ------------------------------------

    def pending_upload(self) -> str | None:
        try:
            return self._pending_upload_file.read_text(encoding="utf-8").strip() or "unknown"
        except FileNotFoundError:
            return None

    def mark_pending_upload(self, what: str) -> None:
        _durable_write(self._pending_upload_file, what)

    def clear_pending_upload(self) -> None:
        self._pending_upload_file.unlink(missing_ok=True)

    def require_no_remote_changes(self, col: Collection, mod_after_sync: int) -> None:
        """Right before a schema change: sync again and check nothing arrived
        since the sync that the preview was measured on (collection mod moves
        only when changes come in; measured). sync_status cannot tell: it
        caches AnkiWeb's answer for minutes."""
        self.sync(col)
        if col.mod != mod_after_sync:
            raise SyncRefused(
                "AnkiWeb changed since the sync a moment ago (another device synced). "
                "Nothing was changed; run the preview again."
            )

    def rollback_upload(self, col: Collection) -> None:
        """After a failed full upload: AnkiWeb still has the previous
        collection; download it, discarding the change. If this fails too,
        the next sync does it (pending_upload stays)."""
        try:
            status = col.sync_status(self._auth())
        except (NetworkError, SyncError) as e:
            raise SyncUnavailable(f"AnkiWeb sync failed: {e}") from e
        self._full_download(col, self._follow_redirect(status.new_endpoint))
        self._succeeded()

    def full_upload(self, col: Collection) -> None:
        """Replace AnkiWeb's collection with this one. Only after a schema
        change the person confirmed; the caller has just synced normally."""
        if col.card_count() == 0:
            raise SyncRefused("Refusing to upload an empty collection over AnkiWeb's.")
        quiesce_media(col)
        col.close_for_full_sync()
        try:
            col.full_upload_or_download(auth=self._auth(), server_usn=None, upload=True)
        except (AnkiException, BackendError) as e:
            # BackendError: e.g. "collection exceeds size limit" (measured).
            raise SyncUnavailable(f"Full upload failed: {e}") from e
        finally:
            col.reopen(after_full_sync=True)
        self._succeeded()

    def _full_download(self, col: Collection, auth: SyncAuth) -> None:
        quiesce_media(col)
        col.close_for_full_sync()
        try:
            col.full_upload_or_download(auth=auth, server_usn=None, upload=False)
        except (NetworkError, SyncError) as e:
            raise SyncUnavailable(f"Full download failed: {e}") from e
        finally:
            col.reopen(after_full_sync=True)

    def backup(self, col: Collection) -> tuple[Path | None, bool]:
        """(path, reused). Anki skips the backup when nothing changed since the
        previous one, in any folder; the newest existing file is then the
        current state. One from backups/auto is copied here first, so its
        rotation cannot delete what a force pull or schema change relies on."""
        self._backup_dir.mkdir(parents=True, exist_ok=True)
        created = col.create_backup(
            backup_folder=str(self._backup_dir), force=True, wait_for_completion=True
        )
        existing = [
            *self._backup_dir.glob("*.colpkg"),
            *self._auto_backup_dir.glob("*.colpkg"),
        ]
        if not existing:
            return None, False
        newest = max(existing, key=lambda p: p.stat().st_mtime)
        if newest.parent == self._auto_backup_dir:
            kept = self._backup_dir / newest.name
            # Copied under another name first: a copy cut short (disk full)
            # must not become the newest "backup".
            partial = kept.with_name(kept.name + ".partial")
            shutil.copy2(newest, partial)
            os.replace(partial, kept)
            newest = kept
        return newest, not created

    def _succeeded(self) -> None:
        self._pending_upload_file.unlink(missing_ok=True)
        self._journal_file.unlink(missing_ok=True)
        self._dirty_file.unlink(missing_ok=True)
        self._last_success = self._clock()


def _durable_write(path: Path, text: str) -> None:
    """Markers that must survive a power loss together with the SQLite
    commit that follows them."""
    with path.open("w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


# Collections whose media sync quiesce_media aborted; Syncer reports them as
# "interrupted" and resume_media_sync restarts them.
_INTERRUPTED: "weakref.WeakSet[Collection]" = weakref.WeakSet()
# Failures of a finished run that quiesce_media read (status calls raise a
# background error only once); Syncer picks them up on its next poll.
_LOST_ERRORS: "weakref.WeakKeyDictionary[Collection, str]" = weakref.WeakKeyDictionary()


def quiesce_media(col: Collection, timeout: float = 10.0) -> None:
    """Stop a running background media sync before the collection is closed.
    The aborted sync is marked interrupted; resume_media_sync restarts it."""
    try:
        if not col.media_sync_status().active:
            return
    except (AnkiException, NetworkError, SyncError) as e:
        _LOST_ERRORS[col] = str(e) or type(e).__name__
        return
    _INTERRUPTED.add(col)
    col.abort_media_sync()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if not col.media_sync_status().active:
                return
        except (AnkiException, NetworkError, SyncError):
            return  # the abort itself is reported as an error
        time.sleep(0.05)
    log.warning("media sync did not stop within %ss", timeout)
