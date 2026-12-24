# Development

- Nix manages dependencies using nixpkgs plus application-local security
  backports in [nix/security-overrides.nix](../nix/security-overrides.nix). The
  `anki==26.9.4` pin in `pyproject.toml` must match nixpkgs' Anki; the Nix
  build fails if they drift. On macOS (local dev only), nixpkgs' Anki does
  not build, so `nix/package.nix` uses upstream's wheel of that same release.
- The overrides also apply when the flake follows a host's nixpkgs.
  They defer to fixed versions of urllib3, multidict and OpenTelemetry.
  Anki imports `orjson`, so on affected revisions we use the
  [Nixpkgs compatibility package](https://github.com/NixOS/nixpkgs/pull/600461)
  backed by MeteorJSON. The audit checks module identity before reporting
  the implementation under its actual package name. After a nixpkgs update,
  review the overrides and remove backports once the supported revisions
  include the fixes.
- Dev: `nix develop` gives the package's Python with runtime and test
  dependencies plus ruff, with `src/` on `PYTHONPATH`; then `pytest` (on every
  core, via pytest-xdist; `-n 0` for one process),
  `ruff check .`, `ruff format --check .`
- Test: `nix build .#default` runs the full suite inside the build (also on
  the deploy box during `nixos-rebuild`)
