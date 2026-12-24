# Configuration

## Standalone server

Follow the [Cloudflare and sync key setup](../README.md#nixos-quickstart).
From a checkout, export the settings below and run `nix run .#default -- serve`.
The server does not automatically load a `.env` file. Use the same public
hostname and port as the tunnel. The default listener is `127.0.0.1:8430`.

See [.env.example](../.env.example) for the variables to export before starting the
server. The server requires `ANKI_MCP_ALLOWED_EMAILS` even on existing installs.
Use comma-separated addresses or a lone `*`. Both settings still require a
valid Cloudflare Access token for this application. Everyone admitted gets
the same access to the collection.

## Custom sync servers

Leave the endpoint unset for AnkiWeb. For a self-hosted server, use the same
trusted URL with `login --endpoint` and `ANKI_MCP_SYNC_ENDPOINT`. Its operator
receives your login credentials, sync key and collection data. Use a separate
account and password. HTTPS protects transport but cannot establish whether
you trust the operator. HTTP is accepted only for localhost or a loopback IP.
The same transport check applies to replacement endpoints returned to this
service by Anki. The service does not restrict HTTPS redirects to the original
domain, as AnkiWeb can move a collection to a different server.

## Access and file permissions

Requests without an Origin header are accepted for native clients. If present,
Origin must be the HTTPS origin of the requested public host. Cross-origin
browser clients are rejected. Cloudflare Access authentication is always required.

On POSIX systems the server sets umask 077 and creates its state directory
with mode 0700. It warns if the directory or sync key grants permissions to
group or others. Existing permissions are left intact. For a dedicated state
directory and key, use modes 0700 and 0600 respectively. When redirecting
`login --print-key` to a new file, set `umask 077` in the shell first.

## NixOS options

See [the module](../nix/module.nix) for all settings. The default memory
limit is `2G`. Set `syncMedia = false` (standalone
`ANKI_MCP_SYNC_MEDIA=false`) to keep the media tools local.

Use `disabledTools` to remove individual tools by name. Unknown names stop
startup. The `"destructive"` group includes `update_note`, `update_notes`,
`find_replace`, `update_note_type`, `delete_notes`, `move_cards`,
`sync_force_pull`, `restructure_note_type` and `change_note_type`.

The last two tools require a full upload. Sync all devices first, then
download the resulting collection on each device. Unsynced reviews can be
lost. A confirmation token checks that the preview is current. The agent
can obtain it itself, so ask to review changes before they are applied.
