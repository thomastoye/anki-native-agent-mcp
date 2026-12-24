{
  config,
  lib,
  pkgs,
  ...
}:

let
  cfg = config.services.ankiNativeAgentMcp;
  stateDir = "/var/lib/anki-native-agent-mcp";
in
{
  options.services.ankiNativeAgentMcp = {
    enable = lib.mkEnableOption "anki-native-agent-mcp remote MCP server (behind Cloudflare Tunnel)";

    package = lib.mkOption {
      type = lib.types.package;
      default = pkgs.callPackage ./package.nix { };
      defaultText = lib.literalExpression "pkgs.callPackage ./package.nix { }";
    };

    hostname = lib.mkOption {
      type = lib.types.str;
      example = "anki-mcp.example.org";
      description = "Public hostname the tunnel maps here (Host allowlist).";
    };

    port = lib.mkOption {
      type = lib.types.port;
      default = 8430;
      description = "Loopback port; the tunnel forwards to it.";
    };

    cfAccess = {
      teamDomain = lib.mkOption {
        type = lib.types.str;
        example = "yourteam.cloudflareaccess.com";
      };
      aud = lib.mkOption {
        type = lib.types.str;
        description = "Access application AUD tag (distinct per app).";
      };
    };

    syncKeyFile = lib.mkOption {
      # A string, not a path: a path literal (./key) would be copied into the
      # world-readable /nix/store.
      type = lib.types.str;
      example = "/run/agenix/anki-sync-key";
      description = ''
        Absolute path of the file holding the AnkiWeb sync key (hkey), e.g. an
        agenix secret, as a string. Read via systemd LoadCredential, so it can
        stay root-owned 0400.
      '';
    };

    allowedEmails = lib.mkOption {
      type = lib.types.nonEmptyListOf (lib.types.strMatching "[^,[:space:]]+");
      example = [ "me@example.org" ];
      description = ''
        Cloudflare Access identities (email) allowed to use the server.
        Set [ "*" ] to allow anyone the Access policy admits.
      '';
    };

    disabledTools = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [ "destructive" ];
      description = ''
        Tools not offered at all, by name, or "destructive" for every tool
        that overwrites or removes data: update_note, update_notes,
        find_replace, update_note_type, delete_notes, move_cards,
        sync_force_pull, restructure_note_type, change_note_type. An unknown
        name stops the service at startup.
      '';
    };

    autoBackupKeep = lib.mkOption {
      type = lib.types.ints.unsigned;
      default = 10;
      description = ''
        Automatic collection backups (no media) before writes, at most every
        30 minutes, in the state directory's backups/auto; the newest this many
        are kept. 0 turns them off.
      '';
    };

    memoryMax = lib.mkOption {
      type = lib.types.str;
      default = "2G";
      description = "systemd MemoryMax: a runaway request kills this service, not another.";
    };

    syncMedia = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = ''
        Sync media files with AnkiWeb in the background (two-way). The first
        sync downloads every media file of the collection into the state
        directory; check its size first.
      '';
    };

    autoSyncAfter = lib.mkOption {
      type = lib.types.ints.positive;
      default = 300;
      description = "Reads sync first if the last successful sync is older than this (seconds).";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion =
          lib.hasPrefix "/" cfg.syncKeyFile && !(lib.hasPrefix builtins.storeDir cfg.syncKeyFile);
        message = "services.ankiNativeAgentMcp.syncKeyFile must be an absolute path outside the Nix store (a secret there is world-readable).";
      }
    ];

    users.users.anki-native-agent-mcp = {
      isSystemUser = true;
      group = "anki-native-agent-mcp";
      description = "anki-native-agent-mcp service user";
    };
    users.groups.anki-native-agent-mcp = { };

    systemd.services.anki-native-agent-mcp = {
      description = "anki-native-agent-mcp remote MCP server (${cfg.hostname})";
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
      wantedBy = [ "multi-user.target" ];
      # A policy refusal at startup (empty AnkiWeb, blocked full sync) fails the
      # same way every time; give up after 5 tries in 10 minutes instead of
      # hitting AnkiWeb every RestartSec forever.
      startLimitBurst = 5;
      startLimitIntervalSec = 600;

      environment = {
        ANKI_MCP_HOST = "127.0.0.1";
        ANKI_MCP_PORT = toString cfg.port;
        ANKI_MCP_ALLOWED_HOSTS = cfg.hostname;
        ANKI_MCP_CF_ACCESS_TEAM_DOMAIN = cfg.cfAccess.teamDomain;
        ANKI_MCP_CF_ACCESS_AUD = cfg.cfAccess.aud;
        ANKI_MCP_ALLOWED_EMAILS = lib.concatStringsSep "," cfg.allowedEmails;
        ANKI_MCP_DISABLED_TOOLS = lib.concatStringsSep "," cfg.disabledTools;
        ANKI_MCP_AUTO_BACKUP_KEEP = toString cfg.autoBackupKeep;
        ANKI_MCP_STATE_DIR = stateDir;
        # %d = systemd credentials directory (intentional specifier expansion).
        ANKI_MCP_SYNC_KEY_FILE = "%d/sync-key";
        ANKI_MCP_AUTO_SYNC_AFTER_SECONDS = toString cfg.autoSyncAfter;
        ANKI_MCP_SYNC_MEDIA = lib.boolToString cfg.syncMedia;
        HOME = stateDir;
      };

      serviceConfig = {
        User = "anki-native-agent-mcp";
        Group = "anki-native-agent-mcp";
        ExecStart = "${lib.getExe cfg.package} serve";
        LoadCredential = [ "sync-key:${cfg.syncKeyFile}" ];
        Restart = "on-failure";
        RestartSec = 10;

        StateDirectory = "anki-native-agent-mcp";
        StateDirectoryMode = "0700";
        WorkingDirectory = stateDir;
        UMask = "0077";

        NoNewPrivileges = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
        PrivateDevices = true;
        ProtectProc = "invisible";
        ProcSubset = "pid";
        ProtectKernelTunables = true;
        ProtectKernelModules = true;
        ProtectKernelLogs = true;
        ProtectControlGroups = true;
        ProtectClock = true;
        ProtectHostname = true;
        RestrictRealtime = true;
        RestrictSUIDSGID = true;
        RestrictNamespaces = true;
        LockPersonality = true;
        MemoryDenyWriteExecute = true;
        SystemCallArchitectures = "native";
        SystemCallFilter = [
          "@system-service"
          "~@privileged"
          "~@resources"
        ];
        RestrictAddressFamilies = [
          "AF_UNIX"
          "AF_INET"
          "AF_INET6"
        ];
        CapabilityBoundingSet = "";
        AmbientCapabilities = "";
        RemoveIPC = true;
        PrivateUsers = true;

        MemoryMax = cfg.memoryMax;
        TasksMax = 256;
      };
    };
  };
}
