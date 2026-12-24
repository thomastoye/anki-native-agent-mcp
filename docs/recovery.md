# Backup and recovery

On NixOS the state directory is `/var/lib/anki-native-agent-mcp`. Standalone
installs use `ANKI_MCP_STATE_DIR`. Paths below are relative to that directory.

| Location | Contents | Retention |
| --- | --- | --- |
| `backups/auto/` | Automatic collection snapshots before writes, at most every 30 minutes | Newest 10 by default (`autoBackupKeep`) |
| `deleted/` | Deleted notes with scheduling in `.apkg` files | 90 days |
| `backups/` | Collection snapshots before force pulls and schema changes | Keep and protect separately |

None of these backups include media. Automatic backups are best effort.
Keep a separate copy of your media and test restoring your backups.

## Resolve a full sync conflict

If a full download would discard local edits, the service refuses it.
Call `unsynced_changes`, save anything you need elsewhere, then use
`sync_force_pull` with the returned token only if you intend to discard
those local changes. This creates a backup before downloading.

## Restore a backup

1. Stop the MCP service and pause syncing on all devices. Copy the entire
   state directory to a safe location before making changes. Preserve any
   newer reviews or edits separately. The packages below omit media. Keep a
   separate copy of `collection.media` or periodically export all decks with
   media and scheduling from Anki Desktop.
2. In Anki Desktop, create a temporary profile, leave it disconnected from
   AnkiWeb and use **File → Import** to inspect a copy of the package.
   - For deleted notes, use `deleted/*.apkg`. These include scheduling.
     Import into a copy of the current collection to check for conflicts.
     Once verified, import into the intended profile and sync normally.
   - For a whole collection, choose a pre-change `.colpkg` from
     `backups/auto/` or `backups/`. Importing it replaces the profile's
     collection, including review history. Verify note counts, specific
     edits and scheduling. For a partial recovery, export just the needed
     notes from the temporary profile and import those into the current one.
3. For a complete rollback, back up the intended desktop profile first,
   import the verified collection there and restore missing media separately.
   Force a one-way sync **upload from the restored desktop** only if you
   intend to replace AnkiWeb. Then download on the other devices. A download
   discards local changes, so preserve those first.
4. Restart the MCP service and check sync status and a few known notes. If
   local changes prevent a full download, review `unsynced_changes` and save
   anything you need before using `sync_force_pull`. A force pull downloads
   the remote collection and cannot restore a local backup.

Tests import both kinds of collection backup into fresh databases and
reimport deleted notes. They do not exercise the desktop UI or a live AnkiWeb
rollback. See the [Anki backup guide](https://docs.ankiweb.net/backups.html).
