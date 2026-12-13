# Process, storage, and dependencies shared across deployment targets.
# Each target extends the service submodule with its own options.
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

    credentials = {
      files = mkOption {
        type = types.attrsOf secretPath;
        default = { };
        description = ''
          Secret files by credential name, which the process reads from
          `credentials.directory`, never from its environment.
        '';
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
      description = "Services to start before this one and their readiness requirements.";
    };

    internet = mkOption {
      type = types.bool;
      default = false;
      description = "Whether to grant direct internet access to the service on deployment.";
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
