# A service of the deployment schema: one process, declared once and rendered
# by the generators of each target, `systemd.nix`, `compose.nix`, and
# `process-compose.nix`.
# It follows the modular services of nixpkgs (`process.argv`, `configData`),
# adding what a locked-down deployment needs on every platform: the volumes it
# writes, the secrets it reads, the port it binds, the services it reaches, and
# whether it reaches the internet.
# Everything not listed is denied, and there is no free-form option of a target,
# so every target confines every service alike and grants only what these name.
# A target leaves out what it cannot express, such as `devices` in a container,
# while Compose confines the network by its topology rather than addresses.
#
# The module arguments `target` (`systemd`, `compose`, or `process-compose`)
# and `pkgs` set the paths and addresses that differ between targets.
{
  lib,
  name,
  config,
  target,
  pkgs,
  ...
}:
let
  inherit (lib) mkOption types;

  pathOrStr = types.coercedTo types.path (path: "${path}") types.str;
  inherit (import ./types.nix lib target) secretPath;
  service = config;
  container = target == "compose";
  # The processes of a development stack keep their volumes in its root.
  volumeRoot = if target == "process-compose" then "data" else "/var";

  volume = types.submodule (
    { name, config, ... }:
    {
      options = {
        kind = mkOption {
          type = types.enum [
            "state"
            "cache"
            "runtime"
          ];
          default = "state";
          description = "Whether the volume holds state to back up, a cache to rebuild, or runtime files such as sockets, which live in memory.";
        };
        readOnly = mkOption {
          type = types.bool;
          default = false;
          description = "Whether the service only reads the volume.";
        };
        directory = mkOption {
          type = types.str;
          default = name;
          description = "The directory of the volume under `/var/lib`, `/var/cache`, or `/run`.";
        };
        path = mkOption {
          type = types.str;
          # Only an image chooses where its volumes go.
          readOnly = !container;
          default =
            {
              state = "${volumeRoot}/lib";
              cache = "${volumeRoot}/cache";
              runtime = if target == "process-compose" then "data/run" else "/run";
            }
            .${config.kind}
            + "/${config.directory}";
          defaultText = lib.literalMD "`/var/lib/<directory>`, `/var/cache/<directory>`, or `/run/<directory>`, below `data` for process-compose";
          description = "Where the volume is mounted, which an upstream image may set in a container.";
        };
      };
    }
  );

  configFile = types.submodule (
    { name, config, ... }:
    {
      options = {
        text = mkOption {
          type = types.str;
          description = "Contents to write unless the service supplies a generated file.";
        };
        format = mkOption {
          type = types.nullOr types.str;
          default = null;
          example = lib.literalExpression ''"''${lib.getExe pkgs.caddy} fmt -"'';
          description = ''
            A command formatting the file at build time, reading it from
            stdin and writing it to stdout, which fails the build on an invalid one.
          '';
        };
        file = mkOption {
          type = types.package;
          default =
            if config.format == null then
              pkgs.writeText name config.text
            else
              pkgs.runCommand name { } "${config.format} < ${pkgs.writeText name config.text} > $out";
          defaultText = lib.literalMD "the formatted text in the store";
          description = "The file in the store, which a host reads and an image carries.";
        };
        path = mkOption {
          type = types.str;
          # Only an image chooses where its configs go.
          readOnly = !container;
          # Each container has a root of its own, so the name alone is unique.
          default = if container then "/etc/${name}" else "${config.file}";
          defaultText = lib.literalMD "`file`, or `/etc/<name>` in a container";
          description = "Where the service reads the file, which an upstream image may set in a container.";
        };
      };
    }
  );

  dependency = types.submodule {
    options = {
      condition = mkOption {
        type = types.enum [
          "started"
          "healthy"
          "completed"
        ];
        default = "started";
        description = "What the dependency must reach before the service starts.";
      };
      required = mkOption {
        type = types.bool;
        default = true;
        description = ''
          Whether the service fails without the dependency.
          An optional one is only ordered before it.
        '';
      };
    };
  };
in
{
  _class = "deployService";

  options = {
    description = mkOption {
      type = types.str;
      default = name;
      description = "One line describing the service.";
    };

    process.argv = mkOption {
      type = types.listOf pathOrStr;
      default = [ ];
      apply =
        argv:
        assert lib.assertMsg (
          container || argv != [ ]
        ) "The service ${name} has no program to run on a host.";
        argv;
      description = ''
        The program and its arguments, without shell escaping, which a host
        needs, while an empty list runs the command of an upstream image.
        A container runs the arguments alone, since the entrypoint of its image is the program.
      '';
    };

    image = mkOption {
      type = types.nullOr types.str;
      default = null;
      description = ''
        The image of the containers, the name of an image of the flake or a
        full reference, such as an upstream image.
      '';
    };

    type = mkOption {
      type = types.enum [
        "daemon"
        "oneshot"
      ];
      default = "daemon";
      description = "A daemon runs until stopped, a oneshot until it is done, before its dependents start.";
    };

    restart = mkOption {
      type = types.enum [
        "always"
        "on-failure"
        "no"
      ];
      default = if config.type == "daemon" then "on-failure" else "no";
      defaultText = lib.literalExpression ''if type == "daemon" then "on-failure" else "no"'';
      description = "When systemd or process-compose restarts the service after it exits.";
    };

    stopTimeout = mkOption {
      type = types.ints.positive;
      default = 10;
      description = "Seconds the service gets to stop before it is killed.";
    };

    user = mkOption {
      type = types.nullOr types.str;
      default = null;
      description = ''
        The dynamic user of the systemd unit, shared by services sharing a volume.
        Defaults to the name of the unit.
      '';
    };

    workingDirectory = mkOption {
      type = types.nullOr types.str;
      default = null;
      description = "The working directory of the process.";
    };

    environment = mkOption {
      type = types.attrsOf types.str;
      default = { };
      description = "Environment variables of the process.";
    };

    environmentFile = mkOption {
      type = types.nullOr secretPath;
      default = null;
      description = "A file of `KEY=VALUE` lines read at start, which override `environment`.";
    };

    path = mkOption {
      type = types.listOf types.package;
      default = [ ];
      description = "Packages whose `bin` directories join the `PATH` of the process on a host, which an image cannot add.";
    };

    configData = mkOption {
      type = types.attrsOf configFile;
      default = { };
      description = "Configuration files, which the process finds at their `path`.";
    };

    volumes = mkOption {
      type = types.attrsOf volume;
      default = { };
      description = "The persistent directories the service reads or writes, by name, shared with the services naming them too.";
    };

    binds = mkOption {
      type = types.attrsOf (
        types.submodule {
          options.readOnly = mkOption {
            type = types.bool;
            default = false;
            description = "Whether the service only reads the path.";
          };
        }
      );
      default = { };
      example = {
        "/run/postgresql" = { };
      };
      description = "Paths of the host the service reaches at the same path, such as the directory of a socket.";
    };

    devices = mkOption {
      type = types.listOf types.str;
      default = [ ];
      example = [ "char-nvidiactl" ];
      description = "Devices of the host the service opens, as systemd's `DeviceAllow=`, which a container is not granted.";
    };

    credentials = {
      files = mkOption {
        type = types.attrsOf secretPath;
        default = { };
        description = ''
          Secret files by credential name, which the process reads from
          `credentials.directory`, never from its environment.
        '';
      };
      imports = mkOption {
        type = types.listOf types.str;
        default = [ ];
        example = [ "app.*" ];
        description = "Globs of further credentials from the credential store of a host, as systemd's `ImportCredential=`.";
      };
      directory = mkOption {
        type = types.str;
        readOnly = true;
        default =
          if container then
            "/run/secrets"
          else if target == "systemd" then
            "%d"
          else
            # Links to the files, which stay outside the store.
            "${pkgs.linkFarm "${name}-credentials" config.credentials.files}";
        defaultText = lib.literalMD "`%d`, `/run/secrets` in a container, or a directory linking the files";
        description = "Where the process finds its credentials, as systemd's `$CREDENTIALS_DIRECTORY`, the mounts of container secrets, or links.";
      };
    };

    port = mkOption {
      type = types.nullOr types.port;
      default = null;
      description = "The TCP port the service listens on, the only one it may bind.";
    };

    bind = mkOption {
      type = types.str;
      default = if container then "0.0.0.0" else "127.0.0.1";
      description = ''
        The address the service listens on, the loopback of the host or the
        networks of its container, which a service on a host may give a
        loopback address of its own, so that a unit reaches it without
        reaching the rest of loopback.
      '';
    };

    host = mkOption {
      type = types.str;
      readOnly = true;
      default = if container then name else config.bind;
      description = "The address its dependents reach it at.";
    };

    url = mkOption {
      type = types.str;
      readOnly = true;
      default = "http://${config.host}:${toString config.port}";
      description = "The HTTP URL of the service.";
    };

    dependsOn = mkOption {
      type = types.attrsOf dependency;
      default = { };
      description = ''
        The services this one needs, which are also the only ones it can reach,
        since every pair of them shares a network of its own.
      '';
    };

    internet = mkOption {
      type = types.bool;
      default = false;
      description = ''
        Whether the service reaches the internet directly, which only a proxy
        needs, since every other service reaches it through the proxy it
        depends on, on a host by listing its address in `allowedAddresses`.
        A systemd unit never reaches a reserved address (`reserved-addresses.nix`),
        while a container joins a plain bridge of its own, `<service>.internet`,
        reaching whatever the container host reaches, private networks included,
        which the proxy must refuse itself.
      '';
    };

    loopback = mkOption {
      type = types.bool;
      default = true;
      description = "Whether a systemd unit reaches the loopback addresses of its host.";
    };

    allowedAddresses = mkOption {
      type = types.listOf types.str;
      default = [ ];
      example = [ "10.0.0.5" ];
      description = "Addresses and CIDR ranges a systemd unit reaches besides loopback, such as the proxy it depends on or private ones.";
    };

    deniedAddresses = mkOption {
      type = types.listOf types.str;
      default = [ ];
      example = [ "192.0.2.10" ];
      description = "Addresses and CIDR ranges a systemd unit never reaches, although they are public.";
    };

    container = {
      user = mkOption {
        type = types.strMatching "[1-9][0-9]*:[1-9][0-9]*";
        default = "65534:65534";
        example = "999:999";
        description = "The unprivileged uid and gid the container runs as, nobody unless an upstream image owns its paths under another.";
      };

      publish = mkOption {
        type = types.listOf types.str;
        default = [ ];
        example = [ "127.0.0.1:8080" ];
        description = "Addresses of the container host its port is published on, while a service on a host binds loopback alone.";
      };

      aliases = mkOption {
        type = types.listOf types.str;
        default = [ ];
        description = "Further names its dependents reach the container by.";
      };

      extraHosts = mkOption {
        type = types.attrsOf types.str;
        default = { };
        example = {
          "host.docker.internal" = "host-gateway";
        };
        description = "Names the container resolves to addresses, such as the gateway to its host.";
      };
    };

    healthcheck = mkOption {
      type = types.nullOr (
        types.submodule (
          { config, ... }:
          {
            options = {
              path = mkOption {
                type = types.nullOr types.str;
                default = null;
                description = "The HTTP path on the service's port that answers successfully once it is ready.";
              };
              command = mkOption {
                type = types.listOf types.str;
                default = [
                  "curl"
                  "-fsS"
                  "http://127.0.0.1:${toString service.port}${config.path}"
                ];
                defaultText = lib.literalMD "a request of `path` with the curl of the images of the flake";
                description = "The command in the container that succeeds once it is ready, such as a probe of its image.";
              };
              interval = mkOption {
                type = types.ints.positive;
                default = 30;
                description = "Seconds between checks.";
              };
              startPeriod = mkOption {
                type = types.ints.unsigned;
                default = 60;
                description = "Seconds after the start in which failures do not count.";
              };
            };
          }
        )
      );
      default = null;
      description = "How to tell that the service is ready.";
    };

    tasksMax = mkOption {
      type = types.ints.positive;
      default = 512;
      description = "The most processes and threads the service may run.";
    };
  };

  # A unit gets its credentials directory from systemd itself.
  config.environment = lib.optionalAttrs (target != "systemd" && config.credentials.files != { }) {
    CREDENTIALS_DIRECTORY = config.credentials.directory;
  };
}
