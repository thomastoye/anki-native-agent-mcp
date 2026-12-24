# Proposal: note types, media and batch edits (refined wishlist)

Status: implemented, with the notes added below (script rule, disabled
tools). One change from the text: `change_note_type` (moving notes to another
note type) also ends in a full upload, through the same path and checks as
`restructure_note_type`. A critical pass over the wishlist "Anki MCP: tools for note
types, media and batch edits" (2026-12-11). Each item below says what to
keep, what to change and what to drop, and why. Facts marked *measured* come
from a spike against Anki 26.9.4 with the bundled sync server (`anki.syncserver`,
same setup as `tests/conftest.py`).

The goal stays the same: an agent builds and maintains decks through the MCP,
with no `.apkg` for the person to import. Several of the proposed mechanisms,
though, conflict with how this server works. Section 1 covers those conflicts,
because they change most of the items.

## 1. What the wishlist gets wrong about this server

### 1.1 Schema changes need a full upload, which today's policy forbids

The wishlist puts schema changes behind `confirm_full_sync: true` and says they
"mark the collection for a one-way upload to AnkiWeb". This server never does a
full upload (`sync.py`: "Full upload: never; the box must not overwrite
AnkiWeb"). After a schema change the post-write sync gets `FULL_SYNC`. The box
is dirty, so it refuses, and so does every later write. The only way out is
`sync_force_pull`, which throws the schema change away. With today's policy,
"confirm full sync" means "lock the server until the change is discarded".

*Measured*, the `required` value of the next `sync_collection` after each
operation on a synced collection:

| Operation | Next sync |
| --- | --- |
| Add a brand-new note type (fields and templates included) | normal |
| Edit a template's front/back HTML, edit CSS | normal |
| Rename a note type, rename a template | normal |
| Rename a field (Anki rewrites the templates too) | normal |
| `find_and_replace` on notes | normal |
| Delete notes, move cards to another deck, delete a deck | normal |
| Add a field | **full sync** |
| Add a template, **even to a type created minutes ago and never synced** | **full sync** |
| Remove a template, reorder templates, reorder fields | **full sync** |
| Change the sort field | **full sync** (the wishlist said no) |
| Remove a field | not measured; assume full sync |

Decision (agreed with the person, 2026-12-11): **schema changes are allowed,
through one dedicated tool that ends in a full upload**, and only after a
preview with a confirm token (`restructure_note_type`, item 4b). All other
tools, and the automatic syncs around every call, keep today's policy and never
upload.

What a full upload does to the other devices (*measured*, three other clients
after the box changed a field and uploaded):

| Other device | Its next sync |
| --- | --- |
| Clean, nothing pending | `FULL_SYNC`, so the person is asked "upload or download?" |
| With an unsynced change (e.g. a review) | `FULL_SYNC`, same question |
| The desktop | `FULL_SYNC`, same question |

So, every time:

- **Every other device asks the person to choose, and the right answer is
  always "Download".** Anki does not pick for them (the server's state is
  `FULL_SYNC`, not `FULL_DOWNLOAD`).
- **Choosing "Download" on a device loses whatever that device had not synced
  yet** (for instance, reviews done since its last sync). Hence "sync every
  device first" in the preview.
- **Choosing "Upload" on a device silently undoes the restructure.** That device
  overwrites AnkiWeb. The box, which is clean by then, takes the next `FULL_SYNC`
  as a download under its normal policy, and the change is gone without an
  error anywhere.
- `sync_status` cannot be used to check whether AnkiWeb has news before
  uploading. *Measured*: it reported `NO_CHANGES` right after another device had
  pushed a note. The tool therefore does a real normal sync right before it
  applies the change (see 4b).

Even with full uploads allowed, avoid them where possible. Each one costs the
person a "choose Download" on every device:

- **The type already has a conditional second template** (e.g. stock "Basic
  (optional reversed card)"): fill the trigger field with `update_notes` /
  `find_replace`. Anki then generates the cards, and that syncs normally.
- **New types are created complete**, with every field and template, including
  reverse templates that may only be wanted later (as `{{#Field}}`
  conditionals). Adding them later is a schema change.
- **Batch schema ops**: one `restructure_note_type` call takes a list of ops and
  does a single upload.

Guard in code: every tool except `restructure_note_type` uses an allowlist of
the operations measured above. After every note type write, assert
`col.schema_changed()` is still false. If it flipped, call `col.undo()` before
the post-write sync and raise. Add one test per allowed operation that syncs
against the bundled server and asserts a normal sync, so an Anki bump that
changes this goes red before deploy (same reasoning as proposal 001).

### 1.2 Sync is automatic, so writes reach AnkiWeb within the same call

"No new tool calls `sync`; responses report `pending` as today" is not how
`AnkiService._write` works. It syncs before and after every write, so `synced`
is the normal outcome and `pending` means something failed. A `delete_notes` is
on AnkiWeb, and soon on the person's phone, before the agent reads the result.
There is no window in which to notice a mistake.

### 1.3 Undo does not help

"Wrap every write in one Anki undo step so a mistake can be undone in the
desktop app" does not work. The undo stack lives in memory in the server
process (*measured*: `col.undo_status()` shows it there). It does not sync, it
is lost on restart and on a full download, and the desktop app never sees it.
No `deleted.txt` was written on deletion either (*measured*). The safety nets
that do exist are:

- a preview with a **stateless content-hash token**, like `unsynced_changes` /
  `sync_force_pull` in proposal 001. The wishlist's "token expires if the
  collection changed" must not use `col.mod`: it moves on reads (`todays_queue`
  selects a deck), which would invalidate previews for no reason. Hash the
  affected notes' `(id, mod, fields, tags)`, as `_token` already does.
- a **`.colpkg` backup** before anything destructive, reusing `Syncer._backup`,
  with the path in the result.

### 1.4 Media does not sync at all

Every sync call is `sync_collection(auth, False)` and `col.sync_media` is
never called (see proposal 001, "Out of scope"). A file stored on the box would
never reach AnkiWeb or a phone, and cards would show broken images everywhere
except in `render_card`. **Media sync is a prerequisite for tool 1**, and it
needs its own design and spike:

- Anki media sync is two-way with no upload-only mode. The first media sync
  **downloads the person's entire media collection** to the server. Check its
  size (`du -sh` on the desktop's `collection.media`) against the server's disk
  first.
- *Measured* against the bundled server: `col.sync_media(auth)` starts a
  background task, polled with `col.media_sync_status()` until it is no longer
  `active`. A box that full-downloaded the collection then got the desktop's
  files. A file the box wrote with `col.media.write_data` reached the desktop
  on its next media sync.
- **Overwriting a file in place does not propagate** (*measured*). After
  rewriting `_example.svg` with new bytes on the box, both sides' media syncs
  reported nothing to do, and the desktop kept the old content. The two copies
  had silently diverged. This confirms dropping `overwrite` in item 1.
- Media sync runs in the background, so it must be finished or aborted
  (`col.abort_media_sync()`) before anything closes the collection
  (`close_for_full_sync` in a force pull, a full download or a full upload).
  Add that to `Syncer`.
- When to run it: after `store_media`, and on the same `auto_sync_after_seconds`
  schedule as reads, not around every call. Results report `media: synced |
  pending | failed: …` separately from `sync`.
- `sync_force_pull` and its backup need a policy for media files the box added
  but has not yet uploaded. Simplest: run a media sync first, and say so in the
  preview if it fails.

### 1.5 Templates and SVGs are code that runs on the person's devices

A note type template, or an SVG embedded in a field, can carry `<script>`, and
Anki runs card JavaScript on desktop and mobile. A tool that writes templates
over a remote MCP can put code on every device the person reviews on. The
realistic threat is prompt injection: note content from a shared deck that
tells the agent to "fix" a template. Mitigation: template, CSS and media writes
report `contains_script: true` (also for `on*=` attributes and `javascript:`
URLs) and refuse unless `allow_script: true`. The tool description tells the
agent to ask the person first.

*Implemented after the whole-project audit:* the same rule now covers note
fields (`add_notes`, `update_note`, `update_notes`, `find_replace`): a field
that gains script it did not have is refused unless `allow_script`; content that
already had script stays editable. `iframe`/`object`/`embed`/`frame` count as
script everywhere. Media accepts only an allowlist of file types (images,
audio/video, fonts, and the scanned text types); `.xht`, `.xsl`, `.shtml`,
`.svgz` and other document types were stored unscanned before.

The review of that change found ways past a regex check (a quoted `>` hiding
an `onerror=`, markup split over two fields, tags shown by `{{Tags}}`, a field
with a video iframe accepting any further script) and false positives
(`&lt;script&gt;`, `x &lt; 5 so one = 1`). Detection now uses an HTML tokenizer
(`html.parser`: respects quoting, decodes entities in attribute values, linear
time) and yields a multiset of script pieces: each `<script>` with its body,
each `on…=` handler with its code, `javascript:`/`vbscript:`/non-image `data:`
URLs in URL attributes, `url(javascript:` and `expression(` in CSS, MathJax
`\href{javascript:`, and elements that load or steer documents (`iframe`,
`object`, `embed`, `base`, `meta`, SVG `animate`/`set`, …). A write is refused
when a field, the note type's templates/CSS, or any rendered card side of the
note (fields and tags filled in) gains a piece. So field text placed inside a
template's own `<script>` counts as new code, and existing script stays as it
is while the text around it is edited. Fields are capped at 500,000
characters. Every text media type is scanned, not only SVG/HTML/CSS.

*Simplified after the merge:* "refuse only new script" was dropped for fields
and templates. A field or template/CSS text that a call *changes* and that
contains script needs `allow_script`, even when the script was there before;
texts left as they were are not checked. Rendered cards still compare before
and after (a scripted template makes every card contain script), with the
plain-text exception for a template's own `<script>`/`on…=` slots. Parsing
moved from `html.parser` to Lexbor (`selectolax`), the HTML5 algorithm browsers
use, linear in length; its time grows with the square of the nesting depth,
so text with more than 10,000 tags counts as unchecked (a write needs
`allow_script`; reads fall back to a crude linear tag strip).

### 1.6 Other corrections

- **AnkiConnect paragraph**: resolved. The server uses the Anki library
  directly, so drop the AnkiConnect action mapping.
- **`INSTRUCTIONS`** in `tools.py` promises "No tool deletes notes or cards"
  and names `sync_force_pull` as the one destructive tool. Tools 4b, 4c and 9
  break both statements. The text must list every destructive tool by name, keeping
  the per-tool permission argument from proposal 001 (destructive things get
  their own tool name).
- **`sync.py`'s docstring** ("Full upload: never") becomes "Full upload: only
  from `restructure_note_type`, after a clean normal sync". The refusal message
  for an upload that AnkiWeb asks for stays as it is.
- **`unsynced_changes` assumes the box never deletes or moves cards** (proposal
  001, "Not covered"). Once tool 9 exists, a delete or move pending during a
  refused full sync is invisible in the preview, and `sync_force_pull` silently
  undoes it. Tool 9 must extend that preview first (see 9).
- **Batch caps.** Large requests are bounded by what a model can emit, not by
  the server. A 20 MB base64 upload or 500 notes × several KB of HTML is not
  something an agent can produce in one tool call. Size caps should reflect that.

## 2. Conventions for the new tools (revised)

- Names, errors and the `{"result": …, "sync": …}` envelope as today. Errors
  name the fix. Resolve names exactly; a "did you mean" list on a miss is fine.
- **Previews.** Bulk, destructive or collection-wide changes take
  `dry_run` (default `true` for those) and return counts, affected decks and up
  to 5 before/after samples, plus a `confirm_token`. The token is a content hash
  of what will change (stateless, no TTL, as in 001). The real call recomputes it
  and refuses on mismatch.
- **Backups** before deletions: `.colpkg` in `<state_dir>/backups/`, path
  returned.
- **No full sync** from any tool except `restructure_note_type`, enforced as
  in 1.1. `Syncer.sync()` keeps refusing an upload that AnkiWeb asks for (empty
  or reset account). The only upload path is a new `Syncer.full_upload(col)`,
  called only by that tool.
- **No undo promises** in docs or descriptions.
- **Validation is Anki's.** Use Anki's own checks rather than a parser of our
  own; map `CardTypeError` and friends to `UserError`.
- **Specific tools over generic ones.** Each tool does one job its name says.
  No mode flags that turn a safe tool into a destructive one (`upsert`,
  `target: "templates"` and `delete_deck` were dropped for this reason). The
  person turns off tools they don't want in their client (see section 7).
- **Sizes.** Results respect `max_response_chars` and page with `next_offset`.
  Inputs are capped per call: count *and* total characters.
- **Untrusted content.** Field, template and media text are data. The server
  never executes them; script detection per 1.5.

## 3. The items

### 1. Media: `store_media`, `list_media`, `get_media`

Verdict: **keep, after media sync (1.4) exists.** Without it the tool is a trap.

`store_media(files: [{filename, text? | data_base64?}])`

- **Drop `url`.** The server sits on a home box behind a tunnel, so a fetch-by-URL
  tool is SSRF into that network (router admin, other loopback services), and a
  prompt-injected note can supply the URL. The agent can fetch the file itself
  and send the bytes.
- **Drop `overwrite`.** Replacing the bytes behind an existing name changes every
  note that references it, including notes the agent never touched. Clients may
  also keep showing a cached copy. Use versioned names (`_diagram_v2.svg`) and
  repoint references with `find_replace`.
- **Never rename silently.** Right, and *measured* worse than the wishlist says:
  `col.media.write_data` on a name with different content stores the file as
  `x-<sha1>.svg` and returns that name. Check `col.media.have()` and compare
  hashes first. Same bytes → `unchanged`. Different bytes → error naming the
  existing SHA-1.
- **File names.** Keep the allowlist (letters, digits, `.`, `_`, `-`). Also
  refuse a leading `.`, NFC-normalise, and cap the length.
- **Check Media.** *Measured*: Anki's reference scan (`files_in_str`) finds
  `<img src>` and `[sound:]` but **not** `<image href>` inside inline SVG, and
  not CSS `url()`. Desktop "Check Media → Delete Unused" will offer to delete
  such files. The fix is Anki's own convention: files whose names start with `_`
  are never reported unused. Make it a rule in the description: **files used from
  templates, CSS or inline SVG must start with `_`.** Better still, refuse
  non-`_` names when `used_from: "template"`.
- **Caps**: about 2 MB per file and 5 MB per call to start; raise if a real use
  needs more. Find out AnkiWeb's media size limits as part of 1.4.
- Script check (1.5) on SVG and HTML files.

`list_media(pattern?, limit, offset)` → name, bytes, sha1, mtime.

- **Drop `with_usage` based on Anki's media check.** That check is a maintenance
  operation, not a query: it can rename files and rewrite references in notes. It
  also scans the whole collection under the service lock. For one file, the usage
  count is a note search on the file name (approximate: substring match). Offer
  it on `get_media`, not across a listing.

`get_media(filename)`:

- SVG and other text: return the text (capped, `truncated`).
- Raster images: return MCP **image content**, so a multimodal client actually
  sees the picture. Base64 inside JSON is useless to a model.

### 2. `create_note_type`

Verdict: **keep, and make "complete at creation" the explicit contract** (1.1).

- Adding a brand-new type syncs normally (*measured*). Any template or field
  added later needs a full sync, even before the first sync. The description must
  say so, so the agent includes every template it might want, using conditional
  `{{#Field}}` templates for optional cards.
- **Do not hand-write the `{{Field}}` validator.** Anki rejects unknown fields
  and fronts with no field (*measured*: `CardTypeError` "Field 'X' not found",
  "Expected to find a field replacement on the front"). A home-grown parser would
  get filters (`{{text:}}`, `{{type:}}`, `{{hint:}}`, `{{tts …:}}`), special
  fields (`{{Tags}}`, `{{Deck}}`, `{{FrontSide}}`, `{{Card}}`) and cloze rules
  wrong.
- `dry_run` renders one sample card per template from optional
  `sample_fields`, using `render_card`'s ephemeral-note path (item 8). A layout
  mistake shows up before the type exists. The type cannot be changed later
  without a full sync, so this matters.
- Drop per-field `sticky`, `rtl`, `font` and `size` from the inputs: defaults are
  fine and the agent has no use for them.
- Refuse an existing name. Script check per 1.5.

### 3. `get_note_type`

Verdict: **keep**, read-only and cheap.

- Return `id`, `name`, `kind`, fields (name, ord), templates (name, ord, front,
  back), `css`, sort field, `note_count` (`models.use_count`), cards per template
  (`models.template_use_count`), and `contains_script`.
- Drop font, size, rtl, sticky and browser formats unless asked (`full: true`).
  They cost tokens and drive no decisions.
- CSS can hold base64-embedded fonts and run to hundreds of KB. Respect
  `max_response_chars`, cut long values with the existing truncation marker, and
  allow `include: ["templates", "css"]`.

### 4. `update_note_type`

Verdict: **keep, cut to the operations that sync normally.**

| op | status |
| --- | --- |
| `set_css` | allowed |
| `set_template` (front/back HTML of an existing template) | allowed, preview by default (see below) |
| `rename_template` | allowed |
| `rename_field` | allowed (*measured*: normal sync; a second client gets the new name, the rewritten template and the note's content, and notes it adds afterwards sync back) |
| `rename` (the type) | allowed |
| `add_template`, `remove_template`, `reposition_template`, `add_field`, `remove_field`, `reposition_field`, `set_sort_field` | **refused here**: "changes the note type's structure, which needs a full upload; use restructure_note_type" |

Why template edits need a preview even though they are "just text":

- **They create cards.** *Measured*: making the second template of "Basic
  (optional reversed card)" unconditional created a card for every note of that
  type at once. Making it conditional again **did not remove** the cards (Anki
  leaves them as "empty cards" for the desktop's Empty Cards tool). One edit on a
  widely used type can add thousands of new cards to the person's daily queue.
  The preview reports `cards_to_create` per template and the decks they land in.
- **They affect every note of the type**, including decks the agent did not
  create. Stock types like "Basic" are used across the whole collection. The
  preview reports `note_count` and affected decks, and renders one sample card
  before and after.
- Script check per 1.5.

All ops in one call go through one `update_dict` or none do (validate everything
first). Then assert `schema_changed()` per 1.1.

### 4b. `restructure_note_type` (new, destructive): schema changes with a full upload

A separate tool rather than a flag on `update_note_type`, for the reason
proposal 001 gave for `sync_force_pull`: clients gate permissions per tool, so
the person can auto-allow `update_note_type` and still get asked before this
one.

```
restructure_note_type(note_type, ops, dry_run=true, confirm_token=None,
                      allow_card_loss=false, allow_data_loss=false)
```

`ops`: any of `add_field(name, position?)`, `remove_field`,
`reposition_field`, `add_template(name, front, back)`, `remove_template`,
`reposition_template`, `set_sort_field`, plus the item 4 ops, so one call
(and one upload) can do everything. One note type per call.

**Dry run** (under the service lock, writes nothing):

1. Normal sync first, as `unsynced_changes` does, so the preview reflects
   AnkiWeb. If that sync is refused, stop: the box is already in a full-sync
   conflict and `sync_force_pull` comes first.
2. Report:
   - the ops;
   - `note_count` and the decks affected;
   - `cards_to_create` per added template, and `cards_to_delete` per removed
     template, with `reviewed_cards_to_delete` (their review history is lost);
   - notes with content in removed fields (`notes_losing_data`, with samples);
   - one sample card rendered before and after;
   - `contains_script` (1.5);
   - a fixed warning for the agent to show the person: "This replaces the whole
     AnkiWeb collection with the server's. Before confirming, sync every other
     device (phone, desktop). Afterwards, each of them asks 'upload or
     download?' on its next sync: choose **Download**. Anything they had not
     synced is lost; choosing Upload undoes this change."
3. `confirm_token`: a content hash of the note type as it is now (fields,
   templates, CSS), the ops, and the ids and hashes of every note losing cards
   or field data. Stateless, as in 001.

**Real call** (`dry_run=false`, token required, all under the lock):

1. Recompute the token. On mismatch, refuse and change nothing.
2. Normal sync. It must succeed and leave nothing pending; otherwise abort with
   nothing changed. Recompute the token again: another device may have just
   pushed edits to this note type.
3. Refuse if `allow_card_loss` / `allow_data_loss` are needed but not set.
   Refuse if the collection has no cards: uploading an empty collection would
   wipe AnkiWeb.
4. Write a `.colpkg` backup. Right after a clean sync, this is a copy of AnkiWeb
   as it was, which the person can restore from Anki desktop.
5. Write a `pending_upload` marker in the state dir (next to `dirty`), then apply
   all ops in one `update_dict`.
6. `Syncer.full_upload(col)`: `close_for_full_sync`, then
   `full_upload_or_download(upload=True)`, then `reopen`. Clear `dirty` and
   `pending_upload`.
7. Return the counts, the backup path and the warning from the dry run again.

**When the upload fails** (network, AnkiWeb size limit): the box holds a changed
collection it cannot normal-sync. AnkiWeb still has the old one. *Measured*
with the bundled server capped at 1 MB (`MAX_SYNC_PAYLOAD_MEGS=1`): the upload
raised `BackendError: collection exceeds size limit`, a second client's next
sync was `NO_CHANGES` with its data intact, and the box kept its change and got
`FULL_SYNC` on the next try. That error is **not** a `SyncError` or
`NetworkError`, so `Syncer.full_upload` must also catch Anki's `BackendError`
(the existing `_full_download` catches only the first two). Every later sync
gets `FULL_SYNC` while the box is dirty, so it refuses, as today. The refusal
message checks `pending_upload` and says so:
"restructure_note_type's upload did not finish. Call it again with
`retry_upload=true` to upload, or sync_force_pull to drop the change." A retry
uploads without re-applying anything, and only when `pending_upload` exists.

AnkiWeb's exact limit is not documented in the library. Anki has a dedicated
`UploadTooLarge` sync error, so the limit exists. The desktop already
full-uploads the same collection whenever it makes a schema change, so the box's
copy should normally pass. If not, the failure path above applies.

### 4c. `change_note_type` (new, destructive): move notes to another note type

The right way to add reverse cards to existing notes whose type has no
reverse template, instead of adding a second note per card. Move the notes
to a type that has the reverse template, keeping their cards and review history. A tool of its own, not an op of
`restructure_note_type`: that one changes one type's shape; this one moves notes
between two types. Each gets a description that says exactly one thing.

*Measured* (`col.models.change_notetype_info` + `change_notetype_of_notes`,
"Basic" → "Basic (optional reversed card)"):

- Card ids, interval and review count are kept for every mapped card.
- It is a schema change (`schema_changed()` flips, next sync `FULL_SYNC`), so it
  ends in a full upload exactly like 4b.
- Afterwards, filling the trigger field (`Add Reverse`) with `update_notes` or
  `find_replace` creates the reverse card, and that syncs **normally**. So the
  full upload is needed once, for the move, not for each card added later.
- Anki's default mapping is by **position** for fields without a matching name
  (Basic → optional reversed gave fields `[0, 1, -1]`, templates `[0, -1]`).
  That happens to be right here, but in general it can silently put "Back" into
  "Extra".

```
change_note_type(note_ids | query, to_note_type, field_map=None, template_map=None,
                 dry_run=true, confirm_token=None,
                 allow_data_loss=false, allow_card_loss=false)
```

- All notes must currently have the same note type (Anki's API takes one old
  type). If they don't, refuse and list the types found.
- `field_map`: `{new_field: old_field | null}`; `template_map` likewise. **Our
  default maps by name only**, not Anki's positional fallback. Anything that
  doesn't match by name stays unmapped, and the preview shows it.
- Old fields with content that map nowhere: `allow_data_loss`. Old templates
  that map nowhere delete their cards: `allow_card_loss`, with
  `reviewed_cards_to_delete` in the preview.
- Cloze ↔ standard: refused in the first version (Anki's mapping rules differ).
- The preview shows the mapping, the counts, the decks, a sample note
  before/after and the same full-upload warning as 4b. The token hashes the
  note ids with their content hashes, both note types and the mapping.
- The real call follows 4b's steps exactly: token, normal sync, token again,
  backup, `pending_upload`, apply, full upload, retry path. Implement this
  sequence once in the service (`_schema_write`) and use it from both tools.
- Cap: 1,000 notes per call. Each call is one full upload, so a larger job
  means several uploads; raise the cap if that becomes a real cost.

Example, end to end, for a deck where reverse cards were once added as
separate notes: `change_note_type` on the original notes (one full upload,
then "Download" on each device), `update_notes` to fill `Add Reverse` where
wanted (normal sync), then `delete_notes` on the separate reverse notes (normal
sync, backup first). Their own review history is lost; the preview shows how
much.

### 5. `update_notes` (batch)

Verdict: **keep, with three changes.**

- **`expected_mod` → `expected_hash`.** `mod` has one-second resolution, so two
  edits in the same second look identical (proposal 001 hit the same problem and
  hashes content for that reason). Search results return a short `hash` per note
  (see 10), and the agent echoes it back.
- **Cap by size, not only count**: 100 notes (as `add_notes`, `MAX_BATCH`) and
  a total-characters cap. 500 notes × several KB is more than a model can emit in
  one call anyway.
- **Drop "one undo step"** (1.3). Validate every note first, then apply the valid
  ones with one `col.update_notes([...])`. Per-note results:
  `updated | unchanged | conflict | not_found | invalid_field`.
- `dry_run` default `false` is right: each edit is spelled out explicitly.
- Keep `update_note` for now. Retire it later if `update_notes` covers it, since
  every tool costs prompt tokens on every turn. *(Shipped with both; retiring
  `update_note` is still open.)*

### 6. `find_replace`

Verdict: **keep the tool, change how it is built.**

- **Do not wrap `col.find_and_replace` for the real call.** It has no dry run,
  its regex dialect is Rust's (replacement groups are `${1}`, not Python's `\1`;
  no lookaround), and the preview would have to reimplement it in Python. Two
  engines mean the preview can differ from the change. Instead, compute the new
  field values on the server in Python and apply them like `update_notes`. Preview
  and apply then run the same code, and the token hashes the exact new values.
- **Regex: literal-only first.** Python's `re` cannot time out, and this runs
  under the service lock, so one catastrophic pattern stalls every request. The
  wishlist's "100 ms per-note timeout" cannot be implemented with `re`. If regex
  is needed, add the `regex` package (it has a `timeout`; *measured*: not in the
  dev shell today, though nixpkgs has it).
- **`query` is required and must not be empty.** The preview lists affected
  decks, so a `deck:Example` that also matches `Example::Old` is visible.
- `fields` as a list is fine with our own implementation. Anki's API only takes
  one field name.
- **Drop `target: "templates"`.** A note type has a handful of templates;
  `get_note_type` + `update_note_type` with its preview is enough, and blind
  replacement across templates is the riskiest version of this tool.
- Document that it is HTML-unaware: `map` also matches inside `src="…"` and
  attributes. That is sometimes the point (renaming a media reference) and
  sometimes a bug.
- Cap at 1,000 notes changed per call.

### 7. Field filters on `search_notes` / `search_cards`

Verdict: **keep `field_info` and head/tail, defer `field_extract`.**

- `field_info: true` → per field `length`, `hash` and `has_html`, plus `media`
  from `col.media.files_in_str`. Note that `<image href>` and CSS `url()` are not
  detected (*measured*), so say "media Anki tracks".
- `field_head` / `field_tail`: cheap and useful, keep.
- `field_extract` (regex capture): the ReDoS problem from item 6, and Python
  `re` running under the lock. Note *selection* by regex already exists in Anki
  search (`"Answer:re:…"`, Rust regex, linear time). Add extraction only with
  the `regex` package and a timeout, and only on `search_notes` first.
- Applied before paging and budgeting, as proposed.

### 8. `render_card`

Verdict: **keep. Read-only, little risk, high value.** Set expectations correctly.

- *Measured*: `card.question()` / `card.answer()` work headless and already
  include the note type CSS as a `<style>` block. `note.ephemeral_card(ord)`
  exists for unsaved notes, so previewing a design before `add_notes` is
  supported.
- **It shows what Anki's renderer produces, not what AnkiMobile displays.** The
  motivating kind of bug (layout that is off only on a phone) depends on the
  client's webview, viewport and platform CSS. `render_card` plus a headless
  browser narrows it down but does not reproduce it. Help a little: wrap the body
  as Anki does (`class="card card{ord+1}"`) and accept `body_classes` (e.g.
  `mobile iphone`, `nightMode`) so templates' per-platform CSS applies.
- Return AV tags as a list (`question_av_tags`) and strip them from the HTML.
- `inline_media` depends on media sync (1.4) and must respect
  `max_response_chars`.
- The returned HTML may contain the template's `<script>`. Fine: the agent
  renders it on its own machine. Flag it with `contains_script`.

### 9. `delete_notes` and `move_cards`

Verdict: **keep, build last, after extending `unsynced_changes`.**

Both sync normally (*measured*), so they reach every device within the same call
(1.2) and cannot be undone (1.3).

- **Prerequisite:** `unsynced_changes` must show pending deletions and card
  moves. Otherwise a refused full sync followed by `sync_force_pull` silently
  brings deleted notes back and moves cards back without telling anyone. Cards
  have `Card.usn` (proposal 001's table), so the scan can include cards. Deletions
  have no API path (graves). Record the deleted note ids and first fields in a
  state-dir file that a successful sync clears, next to the `dirty` flag.
- `delete_notes(note_ids | query, dry_run=true, confirm_token?)`: the preview
  lists count, decks, samples and **`reviewed_cards`**. Refuse notes with review
  history unless `allow_reviewed: true`: deleting them loses the scheduling the
  person built up. A `.colpkg` backup is written before the delete, and its path
  returned. Start with a cap of 100, not 1,000. The token pins the exact note
  ids, so a `query` cannot grow between preview and apply.
- `move_cards(card_ids | query, deck, dry_run=true, confirm_token?)`: refuse
  filtered decks as targets, and handle cards currently sitting in a filtered
  deck (`odid`). `create_deck: true` as proposed.
- **Drop `delete_deck`.** In Anki it deletes every card in the deck and its
  subdecks, which makes it `delete_notes` by query with a harder-to-read preview.
  Add it later for empty decks only, if needed.
- Update `INSTRUCTIONS` (1.6). Both tools get descriptions that say "only when the
  person asked".

### 10. Ids, GUIDs and modification times in results

Verdict: **keep a smaller version.** Every extra key costs tokens on every result,
and this server works hard to keep results small (`compact`, `_drop_empty`).

- `note_id` and `card_ids` are already returned. Add `mod` and a short content
  `hash` (for `expected_hash`) to non-compact note results. On cards add
  `ord`/`template`.
- **Drop `usn` and `note_type_id`.** The agent has no use for a usn
  (`unsynced_changes` covers that need), and `note_type` by name is already
  there. Return `guid` only when it was set explicitly (see below).
- `since_mod`: fine, implemented as in 001 (the `edited:N` pre-filter, then the
  exact `mod` check).
- `guid` on `add_notes`: keep. *Measured*: a custom GUID is kept as given.
  Changes:
  - On a match, return `exists` with `note_id` **and `differs: true/false`**, so
    a re-run that silently keeps stale content is visible.
  - **Drop `upsert`.** The agent can call `update_notes` on the returned
    `note_id`. Two tools with one job each beat a mode flag.
  - A match with a different note type is an error, not `exists`.
  - Validate the GUID: printable ASCII, no tab or whitespace (it ends up in
    exports), at most 64 chars. Suggest a namespaced form (`agent-example-01`)
    in the description, since GUIDs are global to the collection and to every
    `.apkg` the person might import.

## 4. Build order (revised)

Read-only and reversible first, destructive last, and the prerequisites before
the tools that need them.

1. **Read-only** (built on branch `read-only-tools`): `get_note_type` (3),
   `render_card` without media (8), `field_head` / `field_tail` / `field_info` /
   `since_mod` on `search_notes` (7, 10), `mod` / `hash` in note results and
   `template` in card results (10). No sync risk.
2. **Note types**: `create_note_type` (2), `update_note_type` with the allowlist
   and the `schema_changed()` guard (4). Built, with two changes from the
   design above. `create_note_type` has no dry run: rendering needs a saved note
   type, and template HTML can be fixed afterwards with a normal sync, so the
   agent creates the type and checks it with `render_card`. The
   `update_note_type` preview applies the ops to a throwaway copy of the
   collection (closed through Anki's API, copied, reopened; a few ms), so the
   counts are Anki's own and the real collection is never touched. A first
   version applied and undid the ops in place; review showed that a failed undo
   (a renamed undo label, a crash) would let the "dry run" reach AnkiWeb. The
   confirm token also pins the measured outcome, and the real call measures
   again, so it is refused if the notes changed in a way that would create
   different cards. Cards an edit would leave blank (Anki keeps them) are
   reported and pinned too. `unsynced_changes` now also lists note types.
3. **Batch edits**: `update_notes` (5), `find_replace` literal-only (6), `guid` on
   `add_notes` (10). Built without `guid`. Anki 26.9's API has no lookup by
   GUID (no search term, no backend call), so it would need SQL, which this
   project avoids. Re-runs are still caught by the existing first-field
   duplicate check. `find_replace` previews run as reads (synced first, nothing
   marked dirty).
4. **Media sync** (1.4), then `store_media` / `list_media` / `get_media` (1).
   Built without a separate proposal: media sync starts in the background
   after the bootstrap and after every successful collection sync (Anki skips
   the work when the folder is unchanged), and is stopped before anything
   closes the collection (full download, force pull, preview snapshot). An
   aborted sync resumes on the next start. Results of the media tools and
   `sync` report `media: syncing | synced | failed: … | off`. `syncMedia`
   (default on) turns it off. `inline_media` (8) was dropped: images do not
   fit in `max_response_chars` as base64, and `get_media` already returns
   them as image content. Force pull keeps the media folder, so files the
   server stored but had not uploaded yet go up on the next media sync.
   `used_from: "template"` was not added: the tool description states the
   `_` rule and `get_media` warns about unreferenced files without `_`.
   Review found that the local overwrite check is not enough: a name AnkiWeb
   has but the server has not downloaded yet passes it, and the next media
   sync replaces the stored bytes with AnkiWeb's (Anki's media sync favours
   the server). `store_media` therefore first runs a media sync to completion
   and refuses unless it ends `synced`. Names are lowercase only (Anki
   lowercases on some platforms) and not Windows device names; text files
   must be UTF-8; SVG/HTML with embedded documents (`iframe`, `object`,
   `foreignObject`) or non-image `data:` URLs count as script.
5. **Delete and move** (9), after extending `unsynced_changes`. Both deletions
   and card moves are journaled in `<state_dir>/unsynced.jsonl` (note id, first
   field, decks; card id, from, to), cleared by the same successful sync that
   clears `dirty`, and listed by `unsynced_changes` (`deleted_notes`,
   `moved_cards`; the force-pull token covers them). A journal instead of a
   `Card.usn` scan: the scan would load every card on each call. `move_cards`
   refuses cards sitting in a filtered deck instead of moving them out, and caps
   at 500 cards. Review changed three things. The backup is an `.apkg` of just the
   deleted notes with scheduling, one uniquely named file per call in
   `<state_dir>/deleted/`: Anki's own `.colpkg` backups are named by the second
   (a second delete in the same second overwrote the first) and thinned to one
   per day after two days. Both tools refuse to run unless the pre-write sync
   succeeded: Anki merges cards last-writer-wins, so a move left pending was
   silently undone by any later edit of that card on another device.
   "Reviewed" also checks the review log, since Forget with reset counts
   leaves reps at 0. A move that syncs `pending` (only the post-write sync
   failed) can still be overridden by a later edit on another device; the
   tool description says so.
6. **`restructure_note_type`** (4b) and **`change_note_type`** (4c), sharing
   one full-upload path. Built as designed: `AnkiService._schema_write` is the one place
   that full-uploads (sync must succeed, measure on a snapshot copy, token,
   `.colpkg` backup, `pending_upload` marker, apply, `Syncer.full_upload`,
   which also catches `BackendError`). The real call measures once, after its
   sync, so the token is checked against what AnkiWeb has now. A failed
   upload is **rolled back, not retried**: review showed a later retry would
   overwrite whatever other devices synced in between (verified: a review was
   lost). The server downloads AnkiWeb's collection, which the failed upload
   left unchanged; if that fails too, the `pending_upload` marker makes the
   next sync do it, and writes run only online until then. Anki zeroes usns
   before uploading, so after a failure the local collection cannot report
   what it holds; the rollback avoids depending on that. Right before applying,
   a second normal sync must leave the collection's `mod` unchanged (it moves
   only when changes arrive; `sync_status` caches AnkiWeb's answer for
   minutes, so it cannot tell). Removed fields and templates are found by
   their original `ord`, as Anki maps them (ids can be null on note types from
   older Anki versions), and any card deletion the preview did not predict is
   refused. A `restructure_note_type` call with no structural change is
   refused (`update_note_type` does it without a full upload). Script is
   checked per card side before and after. The upload-failure spike is done (4b). They can come
   earlier if reverse cards are urgent: they depend only on step 2 and
   `render_card`.

## 5. Acceptance tests (revised)

Against the bundled sync server, like the existing suites:

- [ ] For each allowed note type op, and for `create_note_type`,
      `find_replace`, `delete_notes` and `move_cards`: after the op, the next sync
      is a normal sync and the box ends up clean.
- [ ] In `update_note_type`, every structure op (add/remove/reorder template
      or field, sort field) is refused *before* anything changes;
      `schema_changed()` stays false and the server keeps syncing.
- [ ] `restructure_note_type` `add_template` with a `{{#Reverse}}` conditional:
      the dry run changes nothing and reports the right `cards_to_create`; the
      real call without a token, or with a stale one, is refused; with a valid
      token it uploads, the box ends clean, and a second client gets `FULL_SYNC`
      and, after downloading, has the new template and cards.
- [ ] A note pushed to the restructured type by another client between the dry
      run and the real call invalidates the token, and nothing is uploaded.
- [ ] Upload fails (sync server stopped after the pre-sync): the next ordinary
      tool call is refused with the `retry_upload` message; `retry_upload=true`
      then completes the upload.
- [ ] `change_note_type` Basic → "Basic (optional reversed card)": card ids and
      scheduling unchanged, a second client sees the new type after
      downloading; then filling `Add Reverse` creates the reverse card with a
      normal sync. Notes of mixed types are refused. An old field with content
      that maps nowhere is refused without `allow_data_loss`.
- [ ] No other tool, and no automatic sync, ever uploads (a stubbed
      `Syncer.full_upload` is only reached from `restructure_note_type` and
      `change_note_type`).
- [ ] `create_note_type` with 2 templates, then `add_notes` with 3 notes, gives
      6 cards. A template referencing a missing field is refused with Anki's
      message.
- [ ] `set_template` preview reports `cards_to_create` equal to the number of
      cards actually created.
- [ ] A template containing `<script>` is refused without `allow_script`.
- [ ] `update_notes` on 100 notes in one call; a stale `expected_hash` gives
      `conflict` for that note only.
- [ ] `find_replace` dry run changes nothing; the real call with the token
      changes exactly the previewed notes, with exactly the previewed values; a
      write in between invalidates the token.
- [ ] `delete_notes` without a token deletes nothing; with it, a `.colpkg`
      exists, the notes are gone on a second client after sync, and
      `unsynced_changes` lists the deletion while a full sync is being refused.
- [ ] Re-running `add_notes` with the same GUIDs creates no duplicates, and
      reports `differs` correctly.
- [ ] (After media sync) a file stored through `store_media` appears on a second
      client after its media sync; storing different bytes under the same name is
      refused, naming the SHA-1, and no `x-<sha1>` file appears.
- [ ] `render_card` matches `card.question()` / `card.answer()` for a cloze
      note and a standard note, and renders an unsaved note.

## 6. Open questions for the person

1. ~~How large is the media collection?~~ Checked: small enough for the
   server.
2. ~~`allow_script`?~~ Decided: yes, template, CSS and media writes with script
   need `allow_script: true` (1.5).
3. ~~Schema changes in Anki desktop only, or allow full uploads?~~ Decided:
   allow them, through `restructure_note_type` with a dry run and token (4b).

## 7. Tool count and turning tools off

With this proposal the server has about 23 tools. The person prefers specific
tools to a few generic ones, and turns off what they don't use in their client.
That works; nothing on the server depends on a tool being enabled. Two things
need care:

- **Cross-references.** `INSTRUCTIONS`, tool descriptions and error messages name
  other tools ("call unsynced_changes", "use restructure_note_type"). With that
  tool turned off, the agent is sent to something it cannot call and may improvise.
  Messages should say what to do in words first and name the tool second
  ("this needs a full upload: use restructure_note_type, or make the change in
  Anki desktop"), so they still make sense when the tool is off.
- **Toggles are per client.** Turning `delete_notes` off in claude.ai does not
  turn it off in Claude Code or any other client using the same server.
  Shipped: a server-side list (`ANKI_MCP_DISABLED_TOOLS`, the NixOS option
  `disabledTools`, `"destructive"` for all of them) that does not register
  those tools at all. It is one place
  for every client, and it holds even if a client misbehaves.

The one real duplicate is `update_note` next to `update_notes`: two tools for the
same job, so the agent has to choose. Remove `update_note` once `update_notes`
has shipped (still open: both are live). `list_media` / `get_media` and the search filters stay as designed.
