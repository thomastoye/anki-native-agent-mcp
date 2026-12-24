{
  description = "anki-native-agent-mcp: headless Anki MCP server synced with AnkiWeb";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs = { self, nixpkgs, flake-utils }:
    flake-utils.lib.eachSystem [ "x86_64-linux" "aarch64-linux" "aarch64-darwin" ] (system:
      let
        pkgs = nixpkgs.legacyPackages.${system};
        package = pkgs.callPackage ./nix/package.nix { };
      in
      {
        # Building runs the test suite.
        packages.default = package;

        # The package's interpreter with its runtime and test dependencies, plus
        # ruff. Everything comes from nixpkgs; src/ is put on PYTHONPATH so the
        # checkout is what gets imported.
        devShells.default = pkgs.mkShell {
          packages = [ package.devEnv pkgs.ruff ];
          shellHook = ''
            export PYTHONPATH="$PWD/src''${PYTHONPATH:+:$PYTHONPATH}"
          '';
        };
      })
    // {
      nixosModules.anki-native-agent-mcp = ./nix/module.nix;
      nixosModules.default = self.nixosModules.anki-native-agent-mcp;
    };
}
