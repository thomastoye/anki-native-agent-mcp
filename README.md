# Anki Native Agent MCP

Use Claude or another remote MCP client to search your Anki collection,
inspect cards, and add or edit notes. The server runs Anki's Python library
on your own machine and syncs with AnkiWeb. Anki Desktop can stay closed.
You don't need AnkiConnect.

For example, ask **“Find the cards due today in my French deck and show me
which ones are missing audio. Don't change anything.”**

This server is designed for one person's collection. Cloudflare Access is
required. Everyone you admit can use the same tools on the same collection.
Changes sync to your other devices.

## NixOS quickstart

You'll need a flake-based NixOS host, a hostname you control in Cloudflare,
and an AnkiWeb account. Sync your devices and export a backup with media
before giving an agent write access.

### 1. Connect Cloudflare

Follow the [Cloudflare setup guide](docs/cloudflare.md) to restrict access
to your email, enable Managed OAuth for your MCP client, and route
`anki-mcp.example.org` to `http://127.0.0.1:8430` through Cloudflare Tunnel.
Save the team domain and application audience (AUD) for step 3.

### 2. Get a sync key

AnkiWeb needs at least one card on first startup. For a new collection,
sync a temporary card from another Anki client. You can delete it after the
first successful startup.

Run this on the host in a private directory outside your Git checkout.
Enter your AnkiWeb email and password when prompted.

```sh
umask 077
nix run github:thomastoye/anki-native-agent-mcp/v1.0.0 -- login --print-key > anki-sync-key &&
  sudo install -m 0400 -o root anki-sync-key /etc/anki-sync-key
```

The key grants access to your collection. Remove the temporary copy after
installation. Keep the key out of Git and the Nix store.

### 3. Enable the service

Add this input to your system flake and include `anki-mcp` in the arguments
to your `outputs` function.

```nix
inputs.anki-mcp.url = "github:thomastoye/anki-native-agent-mcp/v1.0.0";
```

Add the following entries to your host's `nixosSystem.modules` list.
Replace the example hostname, team domain, AUD and email.

```nix
anki-mcp.nixosModules.default
({ pkgs, ... }: {
  services.ankiNativeAgentMcp = {
    enable = true;
    package = anki-mcp.packages.${pkgs.stdenv.hostPlatform.system}.default;
    hostname = "anki-mcp.example.org";
    cfAccess.teamDomain = "yourteam.cloudflareaccess.com";
    cfAccess.aud = "YOUR_ACCESS_APPLICATION_AUD";
    allowedEmails = [ "me@example.org" ];
    syncKeyFile = "/etc/anki-sync-key";
    disabledTools = [ "destructive" ];
  };
})
```

The example disables overwrites and deletions. It still allows adding notes
and media. The first sync downloads the collection and all media, so check
disk space first. Set `syncMedia = false;` to skip media sync.

### 4. Start and verify

Apply your usual `nixos-rebuild switch` and check the service.

```sh
systemctl status anki-native-agent-mcp
journalctl -u anki-native-agent-mcp -n 50
```

Add `https://anki-mcp.example.org/mcp` as a remote MCP connector in
[Claude](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp)
or another compatible client. Sign in through Cloudflare and ask
**“Use list_decks to show my Anki decks.”** You should recognize your deck
names. If the list looks wrong, check the sync account before making edits.

## Further reading

- [Configuration and standalone setup](docs/configuration.md)
- [Backups, sync conflicts and recovery](docs/recovery.md) — automatic backups omit media.
- [Development, testing and Nix dependencies](docs/development.md)

## License

[GNU Affero General Public License, version 3 or later](LICENSE).
