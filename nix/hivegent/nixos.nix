# Native deployment of Hivegent on NixOS: the deployment of `module.nix` as
# confined systemd units (`nix/deploy/systemd.nix`), named `hivegent-<service>`,
# the Caddy site as a virtual host of `services.caddy`, which may serve other
# sites and manage their certificates, and optionally a local PostgreSQL.
# Exposed as `nixosModules.default`, the flake fills in the package defaults.
{
  lib,
  config,
  pkgs,
  utils,
  ...
}:
let
  inherit (lib) mkOption types;
  inherit (import ../deploy/types.nix lib "systemd") extendServices;
  cfg = config.services.hivegent;
  dataDir = cfg.settings.data_dir;

  networkOptions = {
    loopback = mkOption {
      type = types.bool;
      default = true;
      description = "Whether a systemd unit reaches the loopback addresses of its host.";
    };

    hostResolver = mkOption {
      type = types.bool;
      default = true;
      description = "Whether a systemd unit uses the host resolver beyond /etc/hosts.";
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
  };

  # The options a host has beyond the deployment, and how they shape its services.
  host =
    { config, options, ... }:
    let
      hivegent = config;

      # They select the toolchain, the torch wheels, and the plugins of the
      # virtualenv, so they are the package's concern, and a custom package
      # without `override` is used as is without any of them.
      packageOverrides =
        lib.optionalAttrs hivegent.torchCompile { enableTorchCompile = true; }
        // lib.optionalAttrs hivegent.cuda { enableCuda = true; }
        // lib.optionalAttrs (hivegent.plugins != [ ]) { inherit (hivegent) plugins; };

      inherit (hivegent.services)
        backend
        bridge
        platform
        ;
      egressAddresses = lib.optional hivegent.egress.enable hivegent.services.egress.host;
      cache = backend.volumes.hivegent-cache.path;
    in
    {
      options = {
        enable = lib.mkEnableOption "Hivegent";
        services = extendServices networkOptions;

        torchCompile = mkOption {
          type = types.bool;
          default = false;
          description = ''
            Whether docling may wrap its torch document models in
            `torch.compile`, which puts the toolchain TorchInductor needs on the
            wrapper's PATH and keeps its codegen cache, so models compile once
            per torch version. Off by default, since eager inference is fast
            enough for these small models and avoids the latency after every deploy.
          '';
        };

        cuda = mkOption {
          type = types.bool;
          default = false;
          description = ''
            Whether the models of docling, the local embedding model, and the
            local reranker run on an NVIDIA GPU, with PyPI's CUDA build of
            torch. Needs the NVIDIA driver on the host (`hardware.nvidia`).
            The fetcher always prepares models on the CPU.
          '';
        };

        plugins = mkOption {
          type = types.listOf types.path;
          default = [ ];
          example = lib.literalExpression "[ ./hivegent-lookup ]";
          description = ''
            Project directories of Python packages, each with a
            `pyproject.toml`, that advertise `hivegent.plugins` entry points,
            installed into the backend's virtualenv with their dependencies
            from its lock. A plugin loads once `settings.plugins.enabled` names
            it, with its options from `settings.plugins.config.<name>` and its
            secrets from `credentials` such as `PLUGINS__CONFIG__<NAME>__API_KEY`.
            Plugins run in-process with the service's rights, so install only trusted ones.
          '';
        };

        mcpPackages = mkOption {
          type = types.listOf types.package;
          default = [ ];
          example = lib.literalExpression "[ pkgs.nodejs pkgs.uv ]";
          description = ''
            Packages whose `bin` directories join the backend's `PATH`, so the
            `command` of a stdio server of `settings.mcp_servers` resolves.
            The server runs confined as the backend, so one that downloads
            needs the addresses it uses in `allowedAddresses`.
          '';
        };

        environmentFile = mkOption {
          type = types.nullOr types.externalPath;
          default = null;
          example = "/etc/hivegent/hivegent.env";
          description = ''
            The backend's `EnvironmentFile=`, a `KEY=VALUE` file read at start
            that overrides `environment` and the TOML file. Prefer `credentials` for secrets.
          '';
        };

        postgresql.createLocally = mkOption {
          type = types.bool;
          default = false;
          description = ''
            Whether to provision a `hivegent` database owned by a `hivegent`
            role in the host's PostgreSQL, which needs
            `services.postgresql.enable` and pgvector among its `extensions`,
            and connect over its unix socket, authenticated as the backend's
            user by the `peer` rule.
          '';
        };

        web = {
          enable = lib.mkEnableOption "a virtual host of `services.caddy` serving the SPA, the handbook, and the API";

          hostName = mkOption {
            type = types.str;
            example = "hivegent.example.com";
            description = ''
              Site address of the virtual host. A domain makes Caddy manage
              TLS, `:80` or `http://…` serves plain HTTP behind another terminator.
            '';
          };
        };

        bridge = {
          allowedAddresses = mkOption {
            type = types.listOf types.str;
            default = [ ];
            example = [ "10.0.0.5" ];
            description = ''
              Addresses and CIDR ranges the bridge reaches directly, such as
              its identity provider, which `bridge.directHosts` then names, or a
              PostgreSQL on a private network. It reaches every other endpoint
              through the chat proxy alone, so the backend's own,
              `services.hivegent.allowedAddresses`, stay out of its reach.
            '';
          };

          environmentFile = mkOption {
            type = types.nullOr types.externalPath;
            default = null;
            description = "The bridge's `EnvironmentFile=`. Prefer `bridge.credentials` for secrets.";
          };
        };
      };

      config = lib.mkMerge [
        {
          finalPackage =
            if packageOverrides == { } then hivegent.package else hivegent.package.override packageOverrides;

          settings.compute.device = lib.mkIf hivegent.cuda (lib.mkDefault "cuda");
          settings.docs_url = lib.mkIf (hivegent.web.enable && hivegent.web.docs != null) (
            lib.mkDefault "${hivegent.web.docsPath}/"
          );

          services = {
            backend = {
              environment = {
                TORCHINDUCTOR_CACHE_DIR = lib.mkIf hivegent.torchCompile "${cache}/inductor";
                CUDA_CACHE_PATH = lib.mkIf hivegent.cuda "${cache}/cuda";
                PYTORCH_ALLOC_CONF = lib.mkIf hivegent.cuda "expandable_segments:True";
              };
              loopback = false;
              # A forgotten entry would silently cut the backend off its endpoints.
              allowedAddresses =
                assert lib.assertMsg options.allowedAddresses.isDefined
                  "services.hivegent.allowedAddresses must be set, [ ] for local services alone.";
                [ backend.host ] ++ egressAddresses ++ hivegent.allowedAddresses;
              deniedAddresses = [
                platform.host
              ]
              ++ lib.optional hivegent.bridge.enable hivegent.services.chat-proxy.host;
            };

            # The proxy of the model's requests never reaches an operator endpoint.
            egress = lib.mkIf hivegent.egress.enable {
              bind = "127.0.0.4";
              deniedAddresses = hivegent.allowedAddresses;
            };

            platform.bind = "127.0.0.2";
            fetch = {
              environment.DOCLING_INFERENCE_COMPILE_TORCH_MODELS = lib.mkIf hivegent.torchCompile "0";
              loopback = false;
              allowedAddresses = [ platform.host ];
            };
          };
        }

        (lib.mkIf hivegent.postgresql.createLocally {
          settings.db.url = lib.mkDefault "postgresql+psycopg://hivegent@/hivegent?host=/run/postgresql";
        })

        (lib.mkIf hivegent.bridge.enable {
          services.chat-proxy.bind = "127.0.0.3";
          services.bridge = {
            loopback = false;
            allowedAddresses = lib.unique (
              [
                bridge.host
                backend.host
                hivegent.services.chat-proxy.host
              ]
              ++ hivegent.bridge.allowedAddresses
            );
            deniedAddresses = [ platform.host ] ++ egressAddresses;
          };
        })
      ];
    };

  units = import ../deploy/systemd.nix { inherit lib pkgs utils; } {
    prefix = "hivegent-";
    inherit (config.security.pki) caBundle;
    inherit (cfg) services;
  };

  # The backend's environment, identity, and sandbox as `systemd-run`
  # properties, without its confinement, which only a unit of its own gets.
  backendUnit = config.systemd.services.hivegent-backend;
  property =
    name: value:
    "--property=${name}=${if lib.isBool value then lib.boolToString value else toString value}";
  runArgs =
    lib.mapAttrsToList (name: value: "--setenv=${name}=${toString value}") (
      lib.filterAttrs (_: value: value != null) backendUnit.environment
    )
    ++ lib.concatLists (
      lib.mapAttrsToList (name: value: map (property name) (lib.toList value)) (
        removeAttrs backendUnit.serviceConfig [
          "ExecStart"
          "Type"
          "Restart"
          "RestartSec"
          "RestartSteps"
          "RestartMaxDelaySec"
          "RemainAfterExit"
          "TimeoutStopSec"
          "RootDirectory"
          "RuntimeDirectory"
          "InaccessiblePaths"
          "MountAPIVFS"
        ]
      )
    );

  run = "systemd-run --pty --wait --collect --quiet ${lib.escapeShellArgs runArgs} -- ${lib.getExe' cfg.finalPackage "hivegent"}";
  manage = pkgs.writeShellApplication {
    name = "hivegent-manage";
    runtimeInputs = [
      config.systemd.package
      pkgs.coreutils
    ];
    text = ''
      if [ "$(id -u)" -ne 0 ]; then
        echo "hivegent-manage runs hivegent as its service and needs root, e.g. sudo hivegent-manage reset workspace" >&2
        exit 1
      fi

      case "''${1-}" in
        export) exec ${run} "$@" ;;
        reindex | reset) ;;
        *)
          echo "usage: hivegent-manage reindex|reset|export ..., while systemctl restart hivegent-backend migrates and systemctl restart hivegent-fetch downloads the models" >&2
          exit 1
          ;;
      esac

      if systemctl is-active --quiet hivegent-backend.service; then
        trap 'systemctl start hivegent-backend.service' EXIT
        systemctl stop hivegent-backend.service
      fi

      ${run} "$@"
    '';
  };
in
{
  _class = "nixos";

  options.services.hivegent = mkOption {
    type = types.submoduleWith {
      class = "deployStack";
      modules = [
        ./module.nix
        host
      ];
      specialArgs = {
        target = "systemd";
        inherit pkgs;
      };
    };
    default = { };
    description = "Hivegent, its options described in `nix/hivegent/module.nix` and `nix/hivegent/nixos.nix`.";
  };

  config = lib.mkIf cfg.enable (
    lib.mkMerge [
      {
        assertions = [
          {
            assertion = cfg.postgresql.createLocally -> config.services.postgresql.enable;
            message = "`services.hivegent.postgresql.createLocally` requires `services.postgresql.enable = true`.";
          }
          {
            assertion = cfg.bridge.enable -> lib.hasAttrByPath [ "adapters" "teams" ] cfg.bridge.settings;
            message = "`services.hivegent.bridge.settings.adapters.teams` must be set.";
          }
        ];

        warnings =
          lib.optional (cfg.plugins != [ ] && (cfg.settings.plugins.enabled or [ ]) == [ ])
            "`services.hivegent.plugins` installs plugins, but `services.hivegent.settings.plugins.enabled` names none, so none loads.";

        system.checks = [ units.check ];

        # Host administration such as `reset` and `migrate` as the service runs, root only.
        environment.systemPackages = [ manage ];

        systemd.services = units.services;
      }

      {
        users.groups.hivegent-models = { };

        # A stable owner keeps the model tree outside systemd's private dynamic-user directories.
        users.users.hivegent-fetch = {
          isSystemUser = true;
          group = "hivegent-models";
        };

        # Management commands can run before the first download.
        systemd.tmpfiles.settings.hivegent.${cfg.services.backend.volumes.hivegent-models.path}.d = {
          user = "hivegent-fetch";
          group = "hivegent-models";
          mode = "0750";
        };

        systemd.services = {
          hivegent-backend = {
            path = cfg.mcpPackages;
            serviceConfig = {
              User = "hivegent";
              SupplementaryGroups = [ "hivegent-models" ];
              ImportCredential = [ "hivegent.*" ];
              EnvironmentFile = lib.optional (cfg.environmentFile != null) cfg.environmentFile;
              BindPaths = lib.optional (dataDir != cfg.services.backend.volumes.hivegent-data.path) dataDir;
            };
          };

          hivegent-bridge = lib.mkIf cfg.bridge.enable {
            serviceConfig = {
              ImportCredential = [ "hivegent-bridge.*" ];
              EnvironmentFile = lib.optional (cfg.bridge.environmentFile != null) cfg.bridge.environmentFile;
            };
          };

          hivegent-fetch.serviceConfig = {
            ImportCredential = [
              "hivegent.PLUGINS__*"
              "hivegent-fetch.HF_TOKEN"
            ];
            DynamicUser = lib.mkForce false;
            UMask = lib.mkForce "0027";
            StateDirectoryMode = "0750";
            CacheDirectoryMode = "0700";
          };
        };
      }

      (lib.mkIf cfg.cuda {
        systemd.services.hivegent-backend = {
          # The links under /run/opengl-driver point into the driver's store output.
          confinement.packages = [ config.hardware.nvidia.package.out ];
          serviceConfig = {
            PrivateDevices = lib.mkForce false;
            DevicePolicy = "closed";
            DeviceAllow = [
              "char-nvidiactl"
              "char-nvidia-caps"
              "char-nvidia-frontend"
              "char-nvidia-uvm"
            ];
            BindReadOnlyPaths = [ "/run/opengl-driver" ];
          };
        };
      })

      (lib.mkIf cfg.postgresql.createLocally {
        # The bridge keeps its chat state in the same PostgreSQL.
        systemd.services =
          lib.genAttrs ([ "hivegent-backend" ] ++ lib.optional cfg.bridge.enable "hivegent-bridge") (_: {
            serviceConfig.BindPaths = lib.mkBefore [ "/run/postgresql" ];
            after = [ "postgresql.target" ];
            requires = [ "postgresql.target" ];
          })
          // {
            # pgvector is untrusted, so the `hivegent` role cannot create it in
            # its migrations, and the superuser does once the database exists.
            postgresql-setup.script = lib.mkAfter ''
              psql -d hivegent -tAc 'CREATE EXTENSION IF NOT EXISTS vector'
            '';
          };

        services.postgresql = {
          ensureDatabases = [ "hivegent" ];
          ensureUsers = [
            {
              name = "hivegent";
              ensureDBOwnership = true;
            }
          ];
        };
      })

      (lib.mkIf cfg.web.enable {
        services.caddy = {
          enable = lib.mkDefault true;
          virtualHosts.hivegent = {
            inherit (cfg.web) hostName;
            extraConfig = cfg.web.vhost;
          };
        };
      })
    ]
  );
}
