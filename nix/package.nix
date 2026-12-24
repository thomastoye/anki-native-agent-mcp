{
  lib,
  stdenv,
  python3,
  anki,
  fetchPypi,
  fetchFromGitHub,
  fetchurl,
  rustPlatform,
}:

let
  # On Linux this must be the interpreter Anki was built with (nixpkgs `anki`
  # uses python3), because we import its compiled rsbridge.
  python = python3.override (old: {
    packageOverrides = lib.composeManyExtensions [
      (old.packageOverrides or (_: _: { }))
      (import ./security-overrides.nix {
        inherit
          lib
          fetchFromGitHub
          fetchurl
          rustPlatform
          ;
      })
      (self: _: {
        # These only build docs or run dependency tests. Reuse the caller's
        # cached versions instead of rebuilding them for a changed requests.
        inherit (python3.pkgs) sphinx scipy logfire;
        anki =
          let
            dependencies = with self; [
              decorator
              distro
              markdown
              orjson
              protobuf
              requests
              pysocks
              typing-extensions
            ];
          in
          if stdenv.hostPlatform.isLinux then
            # The `anki` module (incl. Rust rsbridge) from nixpkgs' Anki build,
            # without the Qt GUI. anki.lib holds the installed wheels'
            # site-packages. This is what ships.
            self.buildPythonPackage {
              pname = "anki";
              inherit (anki) version;
              format = "other";
              dontUnpack = true;
              dontBuild = true;
              installPhase = ''
                sp=$out/${python3.sitePackages}
                mkdir -p $sp
                cp -r ${anki.lib}/${python3.sitePackages}/anki $sp/
                cp -r ${anki.lib}/${python3.sitePackages}/anki-*.dist-info $sp/
              '';
              inherit dependencies;
            }
          else
            # Local dev on macOS only: nixpkgs' Anki does not build on darwin at
            # the locked revision (its PyQt6 fails to import), and anki.lib comes
            # out of that same GUI build. Use upstream's wheel of the release
            # pyproject.toml pins instead; keep the two in step.
            self.buildPythonPackage {
              pname = "anki";
              version = "26.9.4";
              format = "wheel";
              src = fetchPypi {
                pname = "anki";
                version = "26.9.4";
                format = "wheel";
                dist = "cp310";
                python = "cp310";
                abi = "abi3";
                platform = "macosx_12_0_arm64";
                hash = "sha256-Tp3R43Rxs13/luRIN+o+8mgy1k0uYHlBSij58prf9Mg=";
              };
              inherit dependencies;
            };
      })
    ];
  });

  # Spelled out as `ps.anki`: inside a `with`, the bare name `anki` would resolve
  # to this file's `anki` argument (the desktop app), not the module above.
  dependencies = ps: [
    ps.anki
    ps.mcp
    ps.pyjwt
    ps.cryptography
    ps.pydantic
    ps.pydantic-settings
    ps.uvicorn
    ps.starlette
    ps.selectolax
  ];
  checkDependencies = ps: [
    ps.pytest
    ps.pytest-asyncio
    ps.pytest-xdist
    ps.asgi-lifespan
    ps.httpx
  ];
in
python.pkgs.buildPythonApplication {
  pname = "anki-native-agent-mcp";
  version = "1.0.0";
  pyproject = true;
  src = lib.cleanSource ../.;

  build-system = [ python.pkgs.hatchling ];
  dependencies = dependencies python.pkgs;

  # The full suite runs here, so a nixos-rebuild on the deploy box, CI and a
  # local `nix build` all test against the exact closure that ships. Tests spawn
  # Anki's sync server on 127.0.0.1, which the build sandbox allows.
  nativeCheckInputs = [ python.pkgs.pytestCheckHook ] ++ checkDependencies python.pkgs;
  __darwinAllowLocalNetworking = true;
  preCheck = ''
    export HOME=$(mktemp -d)
  '';
  pythonImportsCheck = [
    "anki_native_agent_mcp.cli"
    "anki.collection"
    "mcp.server.mcpserver"
    "jwt"
  ];

  passthru = {
    # Runtime + test dependencies on the same interpreter, for the dev shell.
    devEnv = python.withPackages (ps: dependencies ps ++ checkDependencies ps);
  };

  meta = {
    license = lib.licenses.agpl3Plus;
    description = "Headless Anki MCP server synced with AnkiWeb";
    mainProgram = "anki-native-agent-mcp";
    platforms = lib.platforms.linux ++ lib.platforms.darwin;
  };
}
