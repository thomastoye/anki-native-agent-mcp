# Connect Cloudflare to Anki Native Agent MCP

Use a domain managed by Cloudflare and a Cloudflare Zero Trust account.
Choose a dedicated hostname such as `anki-mcp.example.org`. Access decides
who can sign in. Tunnel forwards requests to the server on your NixOS host.
The server also checks the signed identity and your email allowlist.

## 1. Protect the hostname before publishing it

1. In Cloudflare Zero Trust, open **Settings** and find your team domain.
   Save the full hostname, such as `yourteam.cloudflareaccess.com`, without
   `https://`. If you're setting up Zero Trust for the first time, choose a
   team name and enable a login method such as One-time PIN.
2. Go to **Access controls → Applications → Add an application → Self-hosted**.
   Name it **Anki MCP**. Add the public hostname `anki-mcp.example.org`
   and leave the path blank to cover the entire host.
3. Add an **Allow** policy. Under **Include**, select **Emails** and enter
   your exact sign-in address. Select your login method for the application.
   Avoid broad Allow or Bypass policies. Everyone admitted shares one collection.
4. Under **Advanced settings**, enable
   [Managed OAuth](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/managed-oauth/).
   In **Allowed redirect URIs**, enter your client's OAuth callback. For
   [Claude](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp)
   use `https://claude.ai/api/mcp/auth_callback`. Leave localhost and loopback
   clients disabled unless your client uses those callbacks.
5. Save the application. In **Applications**, select **Anki MCP** and copy
   the [Application Audience (AUD) Tag](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/#get-your-aud-tag)
   from **Additional settings**.

## 2. Run the tunnel on the NixOS host

If you already run a tunnel on this machine, reuse it and skip to the route.

In the Cloudflare dashboard, open **Networking → Tunnels** and
[create a tunnel](https://developers.cloudflare.com/tunnel/get-started/).
Choose **Cloudflared** and give it a name. From the connector installation
instructions, save only the tunnel token in `/etc/anki-tunnel-token` on
the host. Use a root-owned file with mode `0400`. Keep the token out of Git,
shell history and the Nix store. It is separate from the Anki sync key.

Add this module to the same `nixosSystem.modules` list as the Anki service.

```nix
({ pkgs, ... }: {
  systemd.services.anki-tunnel = {
    wantedBy = [ "multi-user.target" ];
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    serviceConfig = {
      DynamicUser = true;
      LoadCredential = "token:/etc/anki-tunnel-token";
      ExecStart = "${pkgs.cloudflared}/bin/cloudflared tunnel --no-autoupdate run --token-file %d/token";
      Restart = "on-failure";
      RestartSec = 5;
    };
  };
})
```

On the tunnel, add a **Published application** route. Set the hostname to
`anki-mcp.example.org`, leave the path blank, choose **HTTP** and enter
`127.0.0.1:8430` as the service URL. Leave **HTTP Host Header** unset so
the public hostname reaches Anki MCP. Save the route. No inbound firewall
port is needed.

## 3. Match the values and verify

Return to the [NixOS quickstart](../README.md#2-get-a-sync-key).
Use these values in the Anki service module.

| NixOS option | Value from Cloudflare |
| --- | --- |
| `hostname` | Public hostname shared by Access and the tunnel |
| `cfAccess.teamDomain` | Team domain without a scheme or path |
| `cfAccess.aud` | Access application's AUD tag |
| `allowedEmails` | Same email as the Allow policy, which can differ from your AnkiWeb login |

After rebuilding, check that the tunnel is healthy in Cloudflare.
For the module above, inspect `journalctl -u anki-tunnel -n 50` if it isn't.
Then run this without credentials.

```sh
curl -i https://anki-mcp.example.org/mcp
```

Expect HTTP 401 with a `WWW-Authenticate` challenge. A redirect to a login
page suggests checking Managed OAuth. For a 502, check that the Anki service
is listening on the tunnel's local address. For a 421, check the hostname
and Host header. Finally, connect your MCP client to the same URL, sign in
and ask it to list decks. This verifies authenticated access end to end.
