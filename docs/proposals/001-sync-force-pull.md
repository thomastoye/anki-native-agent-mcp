# Proposal: force pull from AnkiWeb, with a preview of what would be lost

Status: implemented in this PR. Decisions: separate tool (agreed), stateless
hash token without TTL (agreed), empty-account guard out of scope, media out of scope,
preview reads Anki through its Python API only, no direct SQL (agreed).

## Problem

The sync policy in `sync.py` is "AnkiWeb is the source of truth": the box never
uploads a full collection, and it only performs a full download when it has no
unsynced changes of its own (the persisted `dirty` flag). When AnkiWeb demands a
full sync (a note type was changed on the desktop, a deck was deleted, …) while
the box is dirty, every tool call fails with `SyncRefused` and the only way out
is to stop the service and delete its state directory by hand.

That is the right default, but two things are missing:

1. **A way to resolve it from the MCP client.** The agent should be able to
   force a full download ("force pull") so the box matches AnkiWeb again,
   without a shell on the host.
2. **A way to see what a force pull would throw away.** Today the dirty flag is
   a single bit. The user cannot tell whether they would lose one note they
   added five minutes ago or a week of edits, so they cannot make an informed
   decision, nor re-create the lost changes on the desktop afterwards.

## What Anki already tracks: `usn = -1`

Anki marks every locally changed row with `usn = -1` (update sequence number
"not yet on the server"). A normal sync sends those rows and stamps them with
the server's usn; a full download replaces the whole database. So "rows with
`usn = -1`" is exactly the set a full download would discard, and it needs no
bookkeeping on our side.

Verified against Anki 26.8 with the bundled sync server (`anki.syncserver`).
The spike used read-only SQL to look at every table at once; the design below
uses only the Python API, and the SQL rows are here only to document what the
database holds.

| Observation | Result |
| --- | --- |
| Tables with a `usn` column | `notes`, `cards`, `revlog`, `decks`, `notetypes`, `templates`, `deck_config`, `tags`, `graves`, `config`, `col` |
| After a full download / normal sync | no `usn = -1` rows in any table except `config` |
| Add a note in a new deck with a new tag, edit another note | `notes: 2, cards: 1, decks: 1, tags: 1` (+ `config` noise) |
| Delete a note | `graves: 2` (one note grave, one card grave) |
| `sync_collection` returns `FULL_SYNC` and we refuse | the `usn = -1` rows are untouched, so a preview after a refusal is accurate |
| `sync_status(auth)` while the server needs a full sync | reports `NORMAL_SYNC`; only `sync_collection` detects the full-sync requirement |
| `full_upload_or_download(upload=False)` with local changes | works whether or not AnkiWeb required a full sync; afterwards no `usn = -1` rows, `sync_status` is `NO_CHANGES` |
| `col` table `ls` (last sync, ms) | updated on every successful sync; a note whose id (creation time in ms) is above it was added since the last sync, otherwise it was edited |
| `col.create_backup(backup_folder, force=True, wait_for_completion=True)` | writes `backup-YYYY-MM-DD-HH.MM.SS.colpkg`, importable in Anki desktop |
| `Note.usn`, `Card.usn`, `col.decks.get(id)["usn"]` | public attributes carrying the same value (`-1` while pending, the server usn after a sync) |
| `col.find_notes("edited:1")` after adding one note and editing another | returns both, so the `edited:N` search is a usable pre-filter for recently touched notes |
| Tags, graves, revlog | no API exposure of their usn; tags ride on their notes and the box never deletes or reviews |

`config` rows are noise (`curModel`, `nextPos`, `_deck_<id>_lastNotetype`, …):
they go to `usn = -1` on every write and even right after a full download. The
preview must ignore that table.

How we read it: through the public object API only. `Note.usn` and
`col.decks.get(id)["usn"]` give the value; the `edited:N` search keeps the
scan to notes touched since the box last synced, so we never load the whole
collection. There is no `usn:` search filter and nothing in the 26.8 backend
RPC surface lists pending rows, so this is the API-shaped way to get the same
answer. Direct SQL through `col.db` was considered and rejected (see
alternatives): it would see tags, graves and revlog too, but nothing in those
tables matters for this box, and the project rule is to use Anki through its
library only.

## Design

Two new tools, one new `Syncer` method and a one-line change to `mark_dirty`.
The existing `sync` tool keeps its signature and semantics.

### 1. `unsynced_changes` (read tool): what a force pull would discard

```
unsynced_changes(limit=50, offset=0, fields=None, exclude_fields=None,
                 strip_html=True, max_card_chars=1000) -> dict
```

Behaviour:

- Attempts a sync first, ignoring the `auto_sync_after_seconds` threshold
  (the user is about to make a destructive decision; stale data is worse than
  one extra round trip). If that normal sync succeeds, there is nothing to lose
  and the tool says so. If it is refused or AnkiWeb is unreachable, the `sync`
  field says why, as on every other tool.
- Collects the pending notes and decks under the service lock
  (`Store.unsynced_changes`):

```json
{
  "result": {
    "counts": {"notes": 2, "decks": 1},
    "notes": [
      {"note_id": 1793013347875, "kind": "added", "note_type": "Basic",
       "deck": "Fr::New", "tags": ["newtag"], "fields": {"Front": "lune", "Back": "moon"}},
      {"note_id": 1793013347790, "kind": "edited", "note_type": "Basic",
       "deck": "Fr", "tags": [], "fields": {"Front": "chat", "Back": "cat (edited)"}}
    ],
    "decks": [{"id": 1793013347874, "name": "Fr::New", "kind": "added"}],
    "page": {"total": 2, "offset": 0, "returned": 2, "next_offset": null, "truncated": false},
    "confirm_token": "9f2c1a7e4b03"
  },
  "sync": "failed: AnkiWeb requires a full sync (...)"
}
```

How the set is found, API only:

- **Anchor: when the box became dirty.** Every write calls `mark_dirty` before
  it touches the collection, and the flag stays until a sync succeeds. Today
  `touch()` refreshes the file on every write; change it to create the file
  only when missing and write the current time into it, so it records the
  moment of the first unsynced write (`Syncer.dirty_since() -> float | None`).
  The time goes in the contents rather than the mtime because a copy or
  restore of the state directory would move an mtime to "now" and silently
  shrink the search window. Not dirty means nothing can be pending, and the
  tool returns an empty preview without scanning.
- **Candidates.** `col.find_notes(f"edited:{days}")` with `days` = days since
  `dirty_since`, plus one for the day-boundary rounding of that search. Of
  those, keep the notes whose `Note.usn == -1`. The pre-filter is only a
  bound on how many notes get loaded; the usn check is what decides.
- **Decks.** `col.decks.all_names_and_ids()`, keep those with
  `col.decks.get(id)["usn"] == -1`. Deck counts are small, no pre-filter needed.
- **`kind`.** Note and deck ids are creation timestamps in ms. An id at or
  after `dirty_since` means the object was created in this unsynced window:
  `added` (a force pull loses it entirely). Otherwise `edited` / `changed`
  (AnkiWeb keeps the version from before). This replaces the `col.ls` reading
  of the first draft, which was SQL.
- **Not covered.** Tags ride on the listed notes. Card scheduling changes and
  review history have no API path and the box never reviews. Deletions
  (graves) likewise, and the box never deletes. If any of that changes, this
  section is revisited.
- `notes` is paged and rendered with the same `FieldView` as the other read
  tools, so a long list does not blow the context and the agent can fetch raw
  HTML to re-create a note elsewhere.
- `confirm_token` is the first 12 hex chars of a SHA-256 over the sorted
  `(note_id, note.mod)` and `(deck_id, deck mtime)` pairs of the whole pending
  set, not the current page. An empty set has a token too, so the force tool
  below works uniformly. The token is stateless (nothing is stored, no TTL):
  the force tool simply recomputes it. `col.mod` would be an even simpler
  token, but it also moves on reads (`todays_queue` sets and restores the
  current deck, a config write), so a preview followed by a queue lookup would
  be invalidated for no reason.

### 2. `sync_force_pull` (destructive tool): replace the local collection with AnkiWeb's

```
sync_force_pull(confirm_token: str) -> dict
```

Behaviour, under the service lock:

1. Recompute the token from the current pending notes and decks. If it differs
   from `confirm_token`, raise `UserError`: "unsynced changes differ from the ones
   you previewed; call unsynced_changes again". This guarantees the agent (and,
   through it, the user) has seen exactly what is about to be discarded, and
   that nothing was written in between.
2. `Syncer.force_pull(col)`:
   - `col.sync_status(auth)` for the `new_endpoint` redirect (cheap meta call,
     no merge). We deliberately do **not** call `sync_collection` first: on a
     normal-sync-able collection that would upload the local changes, which is
     the opposite of what "force pull" promises.
   - `col.create_backup(state_dir / "backups", force=True, wait_for_completion=True)`
     so the discarded rows survive on disk as a `.colpkg` the user can import in
     Anki desktop. Anki rotates this folder with its own daily/weekly/monthly
     retention, which is fine for a last-resort copy.
   - `close_for_full_sync` → `full_upload_or_download(upload=False)` →
     `reopen(after_full_sync=True)`, the same calls the existing clean-path
     full download makes, with the same `SyncUnavailable` mapping.
   - If the downloaded collection has zero cards (AnkiWeb account reset or
     empty), log at error level and say so in the result together with the
     backup path. A pre-download guard is out of scope for now (see below).
   - Clear the dirty flag, record `_last_success`.
3. Return `{"outcome": "full_download", "discarded": <counts>, "backup": "<path>"}`
   with the usual `sync` status field.

The tool docstring states plainly: "Discards every unsynced local change and
downloads AnkiWeb's collection. Only call this after the user has seen the
output of unsynced_changes and explicitly asked for it."

### 3. Messaging changes

- `SyncRefused` for the dirty full-sync case points at the new tools instead of
  "stop the service and delete its state directory". It does not include
  counts: the syncer has no view of the store, and the preview is one call away.
- `INSTRUCTIONS` in `tools.py` currently says "Nothing here can delete data."
  It becomes: "No tool deletes notes or cards. The one destructive tool is
  sync_force_pull, which discards unsynced local changes; preview them with
  unsynced_changes and only call it when the user explicitly asks."
- `README.md` gains two lines on recovery from a refused full sync.

## Separate tool vs. a parameter on `sync`

The ask allowed either. Recommendation: a separate tool, for three reasons.

- **Clients gate permissions per tool, not per argument.** Claude Code,
  claude.ai and most MCP hosts let the user auto-allow `sync` while keeping
  `sync_force_pull` behind an explicit approval prompt. `sync(force_pull=True)`
  cannot be distinguished from `sync()` by any allow-list.
- **The hot path stays simple.** `sync` is called implicitly all the time by the
  agent; its description should not carry a paragraph of destructive-mode
  caveats, and a model is more likely to "helpfully" flip a boolean on a tool
  it already uses than to reach for a tool whose name says `force`.
- **The instructions can make a clean promise.** "Only `sync_force_pull` can
  discard data" is a sentence; "only `sync` with `force_pull=true` and a valid
  token" is not.

The parameter form (`sync(force_pull=False, confirm_token=None)`) would reuse
one tool and one service method, but every argument above outweighs that.

## Alternatives considered

- **Fold the preview into the refusal error.** Cheap, but a `ToolError` string
  cannot be paged or field-filtered, and a dozen edited notes with long fields
  do not fit in an error message. We include the counts there and keep the full
  listing in its own tool.
- **Read the pending set with SQL through `col.db`.** One query per table,
  complete (tags, graves, revlog, deck configs included), and `col.db` is the
  public handle Anki's own Python layer uses. Rejected on principle: this
  project uses Anki only through its library API. For the record, a schema
  change would be caught: Anki is pinned exactly, so the schema can only move
  on a version bump, and the tests run against a real collection created by
  that version, so a bump PR would go red before deploy.
- **Replace the dirty flag with usn checks.** Tempting: the flag is set
  before every write, so a write that fails after `mark_dirty` leaves the box
  "dirty" with nothing to lose. But the flag is also the only signal that
  survives a crash between `mark_dirty` and the write's commit, and it is what
  makes `test_stale_dirty_flag_does_not_block_fresh_bootstrap` meaningful.
  Keep the flag as the gate and as the time anchor for the scan, and let a
  force pull on an empty preview be the cheap fix for a stale flag.
- **No token, just `confirm: bool`.** A boolean cannot prove the agent looked at
  the right thing, and it races with concurrent writes. The token costs one
  SHA-256 over a handful of rows.
- **Token with a TTL.** Would guard against replaying a token from an old
  conversation when the data happens not to have changed, at the cost of
  server-side state or a timestamp inside the token. Rejected: the content
  hash already rejects every intervening write, and stateless is simpler.
- **Auto-backup on every refusal instead of on force pull.** Backups are cheap
  but refusals can repeat on every tool call; one backup at the moment of loss
  is enough.

## Implementation sketch

| File | Change |
| --- | --- |
| `store.py` | `unsynced_changes(dirty_since, limit, offset, view)` and `unsynced_token(dirty_since)`; `edited:N` pre-filter, `Note.usn` / deck `usn` checks, `kind` from ids |
| `sync.py` | `mark_dirty` creates the flag only when missing; `dirty_since()`; `force_pull(col) -> dict`; share the close/download/reopen block with `sync()`; refusal message points at the new tools |
| `service.py` | `unsynced_changes(...)` (always attempts a sync, then reads) and `force_pull(confirm_token)` (token check + `Syncer.force_pull`), both under `_lock` |
| `tools.py` | the two tools, docstrings, `INSTRUCTIONS` |
| `README.md` | document recovery (backups live in `state_dir / "backups"`, already writable under the module's `StateDirectory`) |

Roughly 150 lines of code plus tests.

## Tests

All against the bundled sync server, like the existing suites.

- `test_store_read` / `test_store_write`: notes and decks found with their
  `kind` after add / edit / new deck; a note edited before `dirty_since` and
  already synced is not listed; token stable across calls and changed by any
  write; paging and `FieldView` honoured.
- `test_sync`: `mark_dirty` records the first write time; `force_pull` discards local
  changes, picks up the desktop's schema change, clears the dirty flag, leaves
  `sync_status` at `NO_CHANGES`, writes a `.colpkg`;
  works when no full sync was required (plain overwrite); `SyncUnavailable`
  when offline; behaviour against the empty account (`v:q`).
- `test_service`: token mismatch after a concurrent write is refused and
  nothing is discarded; `unsynced_changes` syncs even inside the auto-sync
  window; lock serialises readers during a force pull (mirror of the existing
  full-download concurrency test).
- `test_tools`: tool list grows by exactly two; `UserError` / `SyncRefused`
  become `ToolError`; a stub `force_pull` receives the token argument.

## Out of scope

- **Empty or reset AnkiWeb account.** `sync_status` cannot tell us the server
  has no collection (that surfaces as `FULL_UPLOAD` only from `sync_collection`,
  which would merge first). The post-download zero-card check plus the backup is
  the guard for now; a pre-download probe can come later if it ever bites.
- **Media.** The box does not sync media at all today: every call is
  `sync_collection(auth, sync_media=False)` and `col.sync_media` is never
  called, so the local media folder stays empty and `server_media_usn` is
  ignored. Reads are unaffected because `strip_html` drops `<img>` and
  `[sound:…]` references; a note added here with a media reference would point
  at a file that exists nowhere. A full download does not transfer media
  either, so neither new tool changes this. Worth its own proposal if
  `add_notes` ever accepts attachments.

## Review notes (post-implementation)

- The pending scan loads each `edited:N` candidate with one backend call
  under the service lock. A mass edit on the desktop inside the dirty window
  (re-tagging thousands of notes) makes `unsynced_changes` slow for that
  window; the box's own writes are small. Acceptable for now, documented here.
- `col.create_backup(force=True)` returns False when nothing changed since the
  previous backup; the result then names that previous file and sets
  `backup_reused`.
