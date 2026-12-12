# CycloneDX SBOM of a shipped artifact, merged from one document per package.
# Each artifact builds its own from the packages it ships, as `passthru.sbom`,
# so an override of the artifact describes what it actually contains.
{
  lib,
  bombon,
  pkgs,
  cyclonedx-spec,
  jq,
  runCommand,
  cyclonedx-gomod,
  cyclonedx-python,
}:
{
  pname ? "hivegent",
  backend ? null,
  frontend ? null,
  smokescreen ? null,
  docs ? null,
  bridge ? null,
  # An image whose own contents are described as well.
  image ? null,
}:
let
  buildSbom = pkgs.callPackage ./sbom { inherit cyclonedx-spec; };
  project = (lib.importTOML ../backend/pyproject.toml).project;

  # An ecosystem that vendors its dependencies into a single derivation needs a
  # tool of its own to describe them; bombon merges whatever a package carries
  # in the `bombonVendoredSbom` passthru, and ships the npm producer.
  # The two below it does not: they run over the built package rather than
  # rebuilding it, and write their document to `$sbom`.
  #
  # `npm sbom --omit dev` also drops a runtime dependency that a dev dependency
  # shares (npm/cli#7909), so the tree is pruned the way `buildNpmPackage` does
  # instead and then described in full.
  npmSbom =
    package:
    (bombon.passthruVendoredSbom.npm package {
      inherit pkgs;
      includeBuildtimeDependencies = true;
    }).overrideAttrs
      (old: {
        passthru = old.passthru // {
          bombonVendoredSbom = old.passthru.bombonVendoredSbom.overrideAttrs (vendored: {
            buildPhase = ''
              npm prune --omit=dev --no-save $npmFlags
              npm pkg delete devDependencies
            ''
            + vendored.buildPhase;
          });
        };
      });

  withVendoredSbom =
    package: env: command:
    package.overrideAttrs (old: {
      passthru = (old.passthru or { }) // {
        bombonVendoredSbom = runCommand "${package.pname}-bombon-vendored-sbom" env ''
          mkdir -p "$out"
          sbom="$out/${package.pname}.cdx.json"
          ${command}
        '';
      };
    });

  # bombon's Go producer leaves license detection off, since resolving a
  # license means fetching the module. The package's module proxy cache
  # (`goModules`) is that fetch, offline. Detected licenses land under
  # `evidence`, where a license matched by its text rather than read from a
  # declaration belongs.
  goSbom =
    package:
    withVendoredSbom package
      {
        nativeBuildInputs = [
          cyclonedx-gomod
          package.go
        ];
        GOFLAGS = "-mod=mod";
        GOPROXY = "file://${package.goModules}";
        GOSUMDB = "off";
      }
      ''
        export HOME="$TMPDIR"
        export GOPATH="$TMPDIR/go"

        # `-version` only has to parse: the main module is the one module the
        # cache cannot serve, and bombon takes the component from Nix anyway.
        cyclonedx-gomod bin \
          -licenses \
          -json \
          -noserial \
          -notimestamp \
          -output-version 1.5 \
          -version v0.0.0 \
          -output "$sbom" \
          ${lib.getExe package}
      '';

  # The Python producer bombon does not ship. uv2nix builds each dependency as
  # its own derivation, so the closure already names them, but those derivations
  # carry no `meta`: the licenses and PyPI names exist only in the dist-info the
  # venv installs, which is what `cyclonedx-py` reads.
  #
  # `--pyproject` is what joins the two graphs: bombon remaps a vendored
  # document's `metadata.component` onto the Nix component that carries it, and
  # a venv scan names no root, so without it the Python tree hangs off a
  # component nothing references.
  #
  # `--gather-license-texts` covers the packages whose `License:` field is prose
  # rather than an SPDX identifier ("Apache 2.0 License"), which cyclonedx-py
  # will not guess an identifier from; the `LICENSE` they ship is the
  # authoritative answer. It gathers one for every package though, so `jq` keeps
  # a text only where the component states its license no other way: 9 of them
  # rather than 69, which is 8 licenses gained for 24 KB.
  pythonSbom =
    package:
    withVendoredSbom package
      {
        nativeBuildInputs = [
          cyclonedx-python
          jq
        ];
      }
      ''
        # The interpreter being read inherits the setup hook's PYTHONPATH, which
        # would put cyclonedx-py's own dependencies in the document as the app's.
        env -u PYTHONPATH cyclonedx-py environment \
          --pyproject ${package.pyproject} \
          --output-reproducible \
          --gather-license-texts \
          --of JSON \
          --sv 1.5 \
          -o gathered.cdx.json \
          ${package.venv}/bin/python

        jq '(.components[]? | select(has("licenses")) | .licenses) |=
              (if any(.license.text | not) then map(select(.license.text | not)) else . end)' \
          gathered.cdx.json > "$sbom"
      '';

  # The document of each shipped package by name.
  builders = {
    # bombon walks `drvAttrs`, so a store path that reaches the closure only
    # interpolated into the wrapper has no derivation to describe it. Naming them
    # one by one is what makes them describable: joining them into a single path
    # first would hand bombon a `paths` list it does not see derivations in, and
    # everything behind it loses its metadata.
    backend =
      package:
      bombon.buildBom (pythonSbom package) {
        extraPaths = package.runtimeInputs ++ [ package.tessdata ];
        # A venv symlinks into each dependency's own store path, so every Python
        # package is a runtime reference of the app as well as a component of the
        # dist-info SBOM. bombon deduplicates on the purl, and `pkg:nix/httpx` is
        # not `pkg:pypi/httpx`, so the Nix view is dropped: it carries neither the
        # license nor the name the ecosystem knows the package by.
        excludes = map (dependency: lib.escapeRegex dependency.outPath) package.venvPackages;
      };
    # The frontend declares what its bundle inlines as runtime dependencies,
    # Tailwind's CSS imports included. The bridge runs from its pruned `node_modules`.
    frontend = package: bombon.buildBom (npmSbom package) { };
    smokescreen = package: bombon.buildBom (goSbom package) { };
    docs = package: bombon.buildBom package { };
    bridge = package: bombon.buildBom (npmSbom package) { };
    # The image itself, whose runtime closure bombon reads from the derivation.
    # It describes only the store paths it can reach through `drvAttrs`, which
    # leaves out the components above with documents of their own.
    image = package: bombon.buildBom package { };
  };

  components =
    lib.mapAttrs'
      (name: package: lib.nameValuePair "components/${name}.cdx.json" (builders.${name} package))
      (
        lib.filterAttrs (_: package: package != null) {
          inherit
            backend
            frontend
            smokescreen
            docs
            bridge
            image
            ;
        }
      );
in
buildSbom {
  inherit pname;
  inherit (project) version license;
  creator = lib.head project.authors;
  inherit components;
}
