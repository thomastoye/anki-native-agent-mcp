# Application-local backports. Keep the caller's Python and prefer fixed packages.
{
  lib,
  fetchFromGitHub,
  fetchurl,
  rustPlatform,
}:
final: prev:
let
  older = name: version: lib.versionOlder prev.${name}.version version;
  # NixOS/nixpkgs#600461. The alias reports the same version as upstream.
  needsAlias =
    lib.versionAtLeast "3.13.0" prev.orjson.version
    && !(lib.any (dep: (dep.pname or "") == "meteorjson") (prev.orjson.dependencies or [ ]));
  meteorjson = final.buildPythonPackage (attrs: {
    pname = "meteorjson";
    version = "3.13.0";
    pyproject = true;
    src = fetchFromGitHub {
      owner = "trailofbits";
      repo = "meteorjson";
      tag = "v${attrs.version}";
      hash = "sha256-NqBn9pSzHWKkMtzb1Ck7KUdK+Ea/t4bvIbz2vuGrqnU=";
    };
    patches = [
      (fetchurl {
        url = "https://raw.githubusercontent.com/NixOS/nixpkgs/a07fac00bfcaa0669e7d5486c7f9615420d1351d/pkgs/development/python-modules/meteorjson/cross-arch-compat.patch";
        sha256 = "9e04b6a3659986d05239019dcb3270081f444e52647570eacef2a49f9f37bee2";
      })
    ];
    cargoDeps = rustPlatform.fetchCargoVendor {
      inherit (attrs) pname version src;
      hash = "sha256-UsBdRcU6YmRNJOQ9KPR182Xvf3cLsyNrt3Jnp6Y2JLQ=";
    };
    nativeBuildInputs = with rustPlatform; [
      cargoSetupHook
      maturinBuildHook
    ];
    pythonImportsCheck = [ "meteorjson" ];
  });

in
{
  # NixOS/nixpkgs#580101
  multidict =
    if !older "multidict" "6.9.1" then
      prev.multidict
    else
      prev.multidict.overridePythonAttrs (old: {
        version = "7.2.1";
        src = fetchFromGitHub {
          owner = "aio-libs";
          repo = "multidict";
          tag = "v7.2.1";
          hash = "sha256-qxBtZg04UED64H5QRBb1Hw5O3pY4I/Jy/N7HamgwKzM=";
        };
        postPatch = (old.postPatch or "") + ''
          substituteInPlace tests/test_leaks.py \
            --replace-fail '"-m", "coverage", "run", ' ""
        '';
      });

  # Nixpkgs c032b778bc11f5bf5d56d11ef8b4cafc13e114ec
  urllib3 =
    if !older "urllib3" "2.8.0" then
      prev.urllib3
    else
      prev.urllib3.overridePythonAttrs {
        version = "2.8.0";
        src = fetchFromGitHub {
          owner = "urllib3";
          repo = "urllib3";
          tag = "2.8.0";
          hash = "sha256-/EABIEAZDr5936K5Utjlx0nsGHWsHoimqC6dGDuOJAo=";
        };
      };

  # Nixpkgs builds the SDK and its test utilities from the API source.
  # Keep the corresponding instrumentation/semantic conventions release in sync.
  opentelemetry-api =
    if !older "opentelemetry-api" "1.45.2" then
      prev.opentelemetry-api
    else
      prev.opentelemetry-api.overridePythonAttrs {
        version = "1.46.1";
        src = fetchFromGitHub {
          owner = "open-telemetry";
          repo = "opentelemetry-python";
          tag = "v1.46.1";
          hash = "sha256-z5sbTaL8foiY1hTrAcQ1dPFgqmzjbL3jdpAQ1Ggz5xI=";
        };
        dependencies = [ final.typing-extensions ];
        pythonRelaxDeps = [ ];
      };
  opentelemetry-instrumentation =
    if !older "opentelemetry-api" "1.45.2" then
      prev.opentelemetry-instrumentation
    else
      prev.opentelemetry-instrumentation.overridePythonAttrs {
        version = "0.67b1";
        src = fetchFromGitHub {
          owner = "open-telemetry";
          repo = "opentelemetry-python-contrib";
          tag = "v0.67b1";
          hash = "sha256-KbHYo6TE0aRto+cB2fcfsDAOobCHl32zawK3hDYB8AY=";
        };
      };
  orjson =
    if !needsAlias then
      prev.orjson
    else
      final.buildPythonPackage (attrs: {
        pname = "orjson";
        inherit (meteorjson) version;
        pyproject = true;
        src = fetchFromGitHub {
          owner = "conda-forge";
          repo = "orjson-feedstock";
          rev = "51622bfa44eb4ee01cab2403ca89cf4a498330c7";
          hash = "sha256-5v/EDgETeUu7077eUUPn6K3MEx+UWNPdxeJuL5vE7FA=";
        };
        sourceRoot = "${attrs.src.name}/recipe/orjson-shim";
        postPatch = ''
          substituteInPlace pyproject.toml --replace-fail 'flit_core>=3.4,<4' flit_core
        '';
        build-system = [ final.flit-core ];
        dependencies = [ meteorjson ];
        nativeCheckInputs = [ final.pytestCheckHook ];
        enabledTestPaths = [
          "../test_orjson_alias.py"
          "../test_security_fixes.py"
        ];
        pythonImportsCheck = [ "orjson" ];
      });
}
