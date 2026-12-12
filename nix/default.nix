{
  inputs,
  moduleWithSystem,
  flake-parts-lib,
  ...
}:
{
  systems = import inputs.systems;

  imports = [
    ./deploy/flake-module.nix
    ./development.nix
    ./treefmt.nix
  ];

  # Native deployment: the deployment of `hivegent/module.nix` as confined
  # systemd units, with the packages defaulting to this flake's builds for the
  # host platform. `moduleWithSystem` resolves `perSystem.config` against the
  # importing system, so a consumer only needs to import the module and set
  # options. It passes only the arguments the function names, so keep `{ config }`.
  flake.nixosModules.default = moduleWithSystem (
    perSystem@{ config }:
    {
      imports = [ ./hivegent/nixos.nix ];
      services.hivegent.imports = [
        (flake-parts-lib.importApply ./hivegent/packages.nix perSystem.config.packages)
      ];
    }
  );

  # Independent instances on one host, each in a container running the module above.
  flake.nixosModules.instances = flake-parts-lib.importApply ./hivegent/instances.nix inputs.self.nixosModules.default;

  perSystem =
    {
      lib,
      pkgs,
      config,
      inputs',
      ...
    }:
    let
      mkSbom = pkgs.callPackage ./sbom.nix {
        # bombon's own entry point, not its flake `lib`, which would evaluate a
        # second nixpkgs instead of the one everything else here is built from.
        bombon = import inputs.bombon { inherit pkgs; };
        inherit (inputs) cyclonedx-spec;
      };
    in
    {
      # Everything the flake builds is checked, derived from `packages` rather
      # than listed beside it so the two cannot drift: a package added below is
      # built by CI without anyone remembering to name it here.  Outputs CI must
      # not build go to `legacyPackages` instead.
      checks =
        config.packages
        // {
          inherit (config.packages.backend.passthru.tests) pytest;
        }
        // lib.optionalAttrs pkgs.stdenv.hostPlatform.isLinux {
          nixos = pkgs.testers.runNixOSTest {
            imports = [ ./hivegent/test.nix ];
            defaults.imports = [ inputs.self.nixosModules.default ];
          };
        };

      deploy = {
        repository = "ghcr.io/dfki-ebls/hivegent";
        # The release the files are built at, whose version tags each image
        # publishes on its own, so one that failed to publish fails the pull
        # instead of mixing releases like `latest` would.  An operator may pick another.
        tag = "\${HIVEGENT_TAG:-${config.packages.backend.version}}";
        inherit (config.packages.backend) version;

        images =
          let
            inherit (config.packages) backend;
            # The handbook of the web image, for the default `web.docsPath` of the containers.
            docs = config.packages.docs.override { sitePath = "/docs/"; };
            labels = title: {
              "org.opencontainers.image.title" = title;
              "org.opencontainers.image.description" = backend.meta.description;
              "org.opencontainers.image.version" = backend.version;
              "org.opencontainers.image.licenses" = backend.meta.license.spdxId;
              "org.opencontainers.image.source" = "https://github.com/dfki-ebls/hivegent";
              "org.opencontainers.image.vendor" = "DFKI";
            };
            notices =
              image:
              pkgs.callPackage ./notices.nix {
                inherit (backend) version;
                inherit (backend.meta) license;
                inherit image;
              };
            sbom =
              name: components: image:
              "${
                mkSbom (
                  components
                  // {
                    pname = "hivegent-${name}";
                    inherit image;
                  }
                )
              }/hivegent-${name}.cdx.json";
          in
          {
            backend = {
              contents = [
                backend
                (notices "backend")
              ];
              labels = labels "Hivegent backend";
              sbom = sbom "backend" { inherit backend; };
            };
            web = {
              contents = [
                pkgs.caddy
                (notices "web")
                (pkgs.linkFarm "hivegent-web-root" {
                  "srv/app" = config.packages.frontend;
                  "srv/docs" = docs;
                })
              ];
              labels = labels "Hivegent web server";
              sbom = sbom "web" {
                inherit (config.packages) frontend;
                inherit docs;
              };
            };
            bridge = {
              contents = [
                config.packages.bridge
                (notices "bridge")
              ];
              labels = labels "Hivegent chat bridge";
              sbom = sbom "bridge" { inherit (config.packages) bridge; };
            };
          };

        # The images run the bridge too.
        release.bridge.enable = true;
        base.imports = [
          ./hivegent/module.nix
          ./hivegent/compose.nix
          (flake-parts-lib.importApply ./hivegent/packages.nix config.packages)
        ];
        stacks.hivegent = ./hivegent/example.nix;
      };

      legacyPackages = {
        # Pushes and signs the index of each image, with the SBOM attested to it,
        # as a nested package of the repository, tagged with the commit too.
        # It refers to the x86_64-linux image from any system, so it is no package.
        docker-manifests = lib.mapAttrs (
          name: _:
          inputs'.flocken.legacyPackages.mkDockerManifest {
            github.enable = true;
            registries."ghcr.io".repo = "dfki-ebls/hivegent/${name}";
            images = [ inputs.self.packages.x86_64-linux."image-${name}" ];
            tags = [ "$GITHUB_SHA" ];
            # `latest` and the version tags cover the release branch.
            autoTags.branch = false;
            cosign.enable = true;
          }
        ) config.deploy.images;
      };

      packages = {
        backend = pkgs.callPackage ../backend {
          inherit (inputs) uv2nix pyproject-nix pyproject-build-systems;
          inherit (config.packages) tessdata;
        };
        frontend = pkgs.callPackage ../frontend { };
        bridge = pkgs.callPackage ../bridge { };
        docs = pkgs.callPackage ../docs {
          inherit ((lib.importTOML ../backend/pyproject.toml).project) version;
        };
        smokescreen = pkgs.callPackage ./smokescreen.nix { };
        tessdata = pkgs.callPackage ./tessdata.nix { };
        # The release's SBOM, which describes the app, while each image carries
        # its own as `passthru.sbom`.
        sbom = mkSbom {
          inherit (config.packages)
            backend
            frontend
            bridge
            smokescreen
            docs
            ;
        };
        # The handbook as GitHub Pages serves it, under the repository's name.
        docs-pages = config.packages.docs.override { sitePath = "/hivegent/"; };
        release-env = pkgs.buildEnv {
          name = "release-env";
          paths = [
            pkgs.nodejs
            config.packages.backend.python
            pkgs.uv
          ];
        };
      };
    };
}
