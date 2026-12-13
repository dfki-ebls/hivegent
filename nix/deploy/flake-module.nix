# A flake-parts module rendering the deployments of a flake from the stack
# modules of `base`, whose `services` follow the schema of `service.nix`: the
# Compose file of each stack (`compose.nix`), and an image per program, each a
# nested package of one repository such as `ghcr.io/<owner>/<project>/<image>`.
# An image runs the program of the service of its name in `base` with
# `release`, and owns the mount points of the volumes of every service running it.
# The NixOS modules render the same stack modules with `systemd.nix`.
{ lib, flake-parts-lib, ... }:
let
  inherit (lib) mkOption types;
in
{
  options.perSystem = flake-parts-lib.mkPerSystemOption (
    { config, pkgs, ... }:
    let
      cfg = config.deploy;

      evalStack =
        modules:
        (lib.evalModules {
          class = "deployStack";
          modules = [
            ./compose.nix
            cfg.base
            { images = lib.mapAttrs (name: _: "${cfg.repository}/${name}:${cfg.tag}") cfg.images; }
          ]
          ++ modules;
          specialArgs = {
            target = "compose";
            inherit pkgs;
          };
        }).config;

      inherit (evalStack [ cfg.release ]) services;

      image =
        name: value:
        let
          service =
            services.${name} or (throw "The image ${name} has no service of its name in the release stack.");
        in
        (pkgs.callPackage ./image.nix {
          name = "${cfg.repository}/${name}";
          tag = cfg.version;
          inherit (value) contents labels;
          inherit (service) port;
          # The program as linked into the root, so a variant of other contents runs its own.
          entrypoint = "/bin/${baseNameOf (lib.head service.process.argv)}";
          directories = lib.concatMapAttrs (
            _: other:
            lib.optionalAttrs (other.image == name) (
              lib.mapAttrs' (_: volume: lib.nameValuePair volume.path other.container.user) (
                lib.filterAttrs (_: volume: !volume.readOnly) other.volumes
              )
            )
          ) services;
        }).overrideAttrs
          (
            # Attached here, so an `override` of the image describes what it contains.
            finalAttrs: prev: {
              passthru =
                prev.passthru
                // lib.optionalAttrs (value.sbom != null) { sbom = value.sbom finalAttrs.finalPackage; };
            }
          );
    in
    {
      options.deploy = {
        repository = mkOption {
          type = types.str;
          example = "ghcr.io/dfki-ebls/hivegent";
          description = "The repository the images are nested packages of.";
        };

        tag = mkOption {
          type = types.str;
          default = "latest";
          description = "The tag of the images the Compose files refer to, which may interpolate a variable such as `\${TAG:-latest}`.";
        };

        version = mkOption {
          type = types.str;
          description = "The version the images are built with.";
        };

        base = mkOption {
          type = types.deferredModule;
          default = { };
          description = "The stack modules every stack shares, evaluated for the target `compose`.";
        };

        release = mkOption {
          type = types.deferredModule;
          default = { };
          description = "Modules added to `base` for the stack the images are built from, enabling every service they run.";
        };

        images = mkOption {
          type = types.attrsOf (
            types.submodule {
              options = {
                contents = mkOption {
                  type = types.listOf types.package;
                  description = "Packages linked into the root of the image, the program's among them.";
                };
                labels = mkOption {
                  type = types.attrsOf types.str;
                  default = { };
                  description = "OCI labels of the image, such as `org.opencontainers.image.source` linking it to its repository.";
                };
                sbom = mkOption {
                  type = types.nullOr (types.functionTo types.str);
                  default = null;
                  description = "The SBOM document of the image, given the image, attached as `passthru.sbom`.";
                };
              };
            }
          );
          default = { };
          description = "The images by name, built as the packages `image-<name>` on Linux.";
        };

        stacks = mkOption {
          type = types.attrsOf types.deferredModule;
          default = { };
          description = "The modules of the Compose stacks added to `base` by name, built as the packages `compose-<name>`.";
        };
      };

      config.packages =
        lib.optionalAttrs pkgs.stdenv.hostPlatform.isLinux (
          lib.mapAttrs' (name: value: lib.nameValuePair "image-${name}" (image name value)) cfg.images
        )
        // lib.mapAttrs' (
          name: stack:
          lib.nameValuePair "compose-${name}"
            (evalStack [
              stack
              { name = lib.mkDefault name; }
            ]).compose
        ) cfg.stacks;
    }
  );
}
