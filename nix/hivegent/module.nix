# The deployment of Hivegent, the same on every target: the options an
# operator sets and the services of the schema in `nix/deploy` they make, the
# backend, its model fetcher, the egress proxy of its web tools, the chat
# bridge, and separate proxies for model downloads and chat platforms.
# The Caddy site serving the SPA and proxying the API is `web.vhost`.
#
# `nixos.nix`, `compose.nix`, and `dev.nix` render it, and add what only their target has.
{
  lib,
  config,
  pkgs,
  target,
  ...
}:
let
  inherit (lib) mkOption types;
  cfg = config;
  inherit (cfg.services)
    backend
    bridge
    fetch
    ;
  container = target == "compose";

  inherit (import ../deploy/types.nix lib target) secretPath;

  tomlFormat = pkgs.formats.toml { };
  jsonFormat = pkgs.formats.json { };

  # An origin the CSP may name, without a path, credentials, or a separator.
  originPattern = "https?://([A-Za-z0-9.-]+|\\[[0-9A-Fa-f:.]+])(:[0-9]+)?";

  credentials = component: lib.mapAttrs' (name: lib.nameValuePair "${component}.${name}");

  # A container serves the files of its image, a host those of the store.
  served =
    path: package:
    if package == null then
      null
    else if container then
      path
    else
      package;

  # The service reads the settings, the fetcher too.
  configToml.file = tomlFormat.generate "config.toml" cfg.settings;

  dataDir = backend.volumes.hivegent-data.path;
  models = backend.volumes.hivegent-models.path;
  fetchCache = fetch.volumes.hivegent-fetch-cache.path;

  # Shared by the backend and the fetcher, each reading its own copy of the settings.
  environment =
    service: cache:
    import ../environment.nix
    // {
      HIVEGENT_CONFIG_FILE = service.configData."config.toml".path;
      HF_HOME = models;
      HF_XET_CACHE = "${cache}/xet";
      HF_MODULES_CACHE = "${cache}/modules";
      DOCLING_CACHE_DIR = "${models}/docling";
      TIKTOKEN_CACHE_DIR = "${models}/tiktoken";
      XDG_CACHE_HOME = cache;
    };
in
{
  _class = "deployStack";
  imports = [ ./network.nix ];

  options = {
    services = mkOption {
      type = types.attrsOf (
        types.submoduleWith {
          class = "deployService";
          modules = [ ../deploy/service.nix ];
          specialArgs = { inherit target pkgs; };
        }
      );
      default = { };
      description = "The services of the deployment, which the target renders.";
    };

    package = mkOption {
      type = types.package;
      description = ''
        The backend, providing `bin/hivegent`, whose wrapper contains every
        tool it runs, such as jq, poppler, and ripgrep.
        Defaults to the `backend` package of the hivegent flake.
      '';
    };

    finalPackage = mkOption {
      type = types.package;
      default = cfg.package;
      defaultText = lib.literalExpression "package";
      internal = true;
      description = "The backend the services run, `package` with the target's overrides.";
    };

    port = mkOption {
      type = types.port;
      default = 8000;
      description = "Port the backend listens on, only reachable by the web server and the bridge.";
    };

    settings = mkOption {
      inherit (tomlFormat) type;
      default = { };
      example = lib.literalExpression ''
        {
          auth = {
            issuer = "https://auth.example.com";
            audience = [ "hivegent-spa" ];
          };
          llm = {
            default = "qwen";
            providers.local = {
              base_url = "http://localhost:18000/v1";
              inference_provider = "llama.cpp";
            };
            models.qwen = {
              provider = "local";
              model = "qwen3.8-27b";
              family = "qwen";
              label = "Qwen 3.8 27B";
              reasoning = [ "low" "medium" "high" ];
              reasoning_overrides.high = "xhigh";
              vision = true;
            };
          };
          mcp_servers.crm = {
            url = "https://crm.example.com/mcp";
            groups = [ "sales" ];
            allowed_tools = [ "find_contact" ];
            effects.find_contact = "read";
            oauth = {
              client_id = "hivegent";
              issuer = "https://id.example.com";
            };
          };
          sources.handbook = {
            connector = "webdav";
            url = "https://cloud.example.com/remote.php/dav/files/hivegent/Handbook/";
            username = "hivegent";
            groups = [ "sales" ];
          };
        }
      '';
      description = ''
        Hivegent's TOML config, passed as `HIVEGENT_CONFIG_FILE`, where nested
        attribute sets become tables.

        Do NOT put secrets here, they belong in `credentials`, which take
        precedence over the TOML file, such as an LLM provider's key as
        `LLM__PROVIDERS__<ID>__API_KEY`.

        `llm` holds the model catalog: `providers` and `models` keyed by id,
        and the roles `default`, `aux`, and `stt` naming models by id.
        Users pick only among the catalog's chat models.

        `auth.issuer` is required, `hivegent serve` refuses to start without it.
        `mcp.base_url` serves the `/mcp` endpoint.

        `mcp_servers.<id>` connects an external MCP server, whose tools the
        agent is offered as `<id>_<tool>`, with a `url` for a Streamable HTTP
        endpoint and a `command` for a subprocess, as in MCP client configs.
        An HTTP server has its secrets as `credentials` such as
        `MCP_SERVERS__<ID>__OAUTH__CLIENT_SECRET` or
        `MCP_SERVERS__<ID>__SECRET_HEADERS__<NAME>`, a stdio server as
        `MCP_SERVERS__<ID>__SECRET_ENV__<NAME>`.

        `sources.<id>` mirrors an external file store, such as a Nextcloud
        folder over WebDAV, for the members of its `groups`, with its password
        as the credential `SOURCES__<ID>__PASSWORD`.

        `skills.dir` names a directory of global skills, one folder with a
        `SKILL.md` each. `llm.instructions` holds the operator's own
        instructions, which every chat follows.

        Configure outbound access in `network` and extra environment variables
        per service in `services.<name>.environment`.
      '';
    };

    credentials = mkOption {
      type = types.attrsOf secretPath;
      default = { };
      example = {
        LLM__PROVIDERS__LOCAL__API_KEY = "/run/secrets/hivegent-llm-api-key";
        TRANSPARENCY__SECRET_KEY = "/run/secrets/hivegent-transparency-secret-key";
        MCP__CONFIRMATION_KEY = "/run/secrets/hivegent-mcp-confirmation-key";
      };
      description = ''
        Secret files of the backend by the setting they supply, such as
        `LLM__PROVIDERS__LOCAL__API_KEY` for `HIVEGENT_LLM__PROVIDERS__LOCAL__API_KEY`.
        The backend reads each as the credential `hivegent.<NAME>`, never from
        its environment, and only the fetcher reads those named `PLUGINS__*` too.
        The files stay outside the Nix store, such as sops-nix or agenix secrets.
      '';
    };

    hfToken = mkOption {
      type = types.nullOr secretPath;
      default = null;
      example = "/run/secrets/huggingface-token";
      description = ''
        The file of the Hugging Face token of gated models, which only the
        fetcher reads, as the credential `hivegent-fetch.HF_TOKEN`.
      '';
    };

    limits = {
      maxFileSizeBytes = mkOption {
        type = types.ints.positive;
        default = 50 * 1024 * 1024;
        description = ''
          Maximum size in bytes of a single uploaded file, which the backend
          enforces and the web server caps request bodies just above.
        '';
      };

      maxCollectionSizeBytes = mkOption {
        type = types.ints.positive;
        default = 512 * 1024 * 1024;
        description = ''
          Maximum decompressed size in bytes of an uploaded collection ZIP,
          which the backend enforces and the web server caps the bodies of
          `/api/v1/documents/collections/*` just above.
        '';
      };
    };

    web = {
      frontend = mkOption {
        type = types.nullOr types.package;
        default = null;
        description = ''
          The built SPA, served as static files, or `null` to serve the API
          alone and answer every other path with 404.
          Defaults to the `frontend` package of the hivegent flake.
        '';
      };

      docs = mkOption {
        type = types.nullOr types.package;
        default = null;
        description = ''
          The built handbook, served under `docsPath`, or `null` to keep that
          path private (404). Defaults to the `docs` package of the hivegent
          flake, built for `docsPath`.
        '';
      };

      docsPath = mkOption {
        type = types.strMatching "(/[^/]+)+";
        default = "/docs";
        description = "URL prefix the handbook is mounted at, starting with a slash and ending without one.";
      };

      idpOrigins = mkOption {
        type = types.listOf (types.strMatching originPattern);
        default = [ ];
        example = [ "https://auth.example.com" ];
        description = ''
          Origins of the OIDC provider, which the SPA's Content-Security-Policy
          lets it fetch from and frame for the sign-in, usually the origin of
          the issuer plus any further origin the provider signs in on.
        '';
      };

      hsts = mkOption {
        type = types.bool;
        default = true;
        description = ''
          Whether to send `Strict-Transport-Security`, which takes effect over
          TLS alone. Turn it off where another proxy terminates TLS and sends it.
        '';
      };

      extraConfig = mkOption {
        type = types.lines;
        default = "";
        description = ''
          Caddy directives placed before the API and SPA handlers, for
          deployment-specific hardening such as geoblocking or client address
          allow lists. A blocking `handle` here wins over the bundled ones.
        '';
      };

      vhost = mkOption {
        type = types.lines;
        readOnly = true;
        description = "The body of the Caddy site serving Hivegent.";
      };
    };

    bridge = {
      enable = lib.mkEnableOption "the chat bridge, relaying between Hivegent and chat platforms such as Teams";

      package = mkOption {
        type = types.package;
        description = "The bridge, providing `bin/hivegent-bridge`. Defaults to the `bridge` package of the hivegent flake.";
      };

      port = mkOption {
        type = types.port;
        default = 3003;
        description = "Port the bridge receives the webhooks of chat platforms on.";
      };

      settings = mkOption {
        inherit (jsonFormat) type;
        default = { };
        example = lib.literalExpression ''
          {
            oidc = {
              issuer = "https://auth.example.com";
              clientId = "hivegent-bot";
            };
            botUserName = "hivegent";
            adapters.teams = true;
            teams = {
              appId = "00000000-0000-0000-0000-000000000000";
              tenantId = "00000000-0000-0000-0000-000000000000";
              allowedTenants = [ "00000000-0000-0000-0000-000000000000" ];
            };
          }
        '';
        description = ''
          The bridge's JSON config, which it validates strictly, while
          `backendUrl`, `host`, `port`, and `privateBackend` come from the deployment.
          `adapters.teams` is required, and the Teams adapter refuses to
          start without `oidc` and a `teams` section with a nonempty
          `allowedTenants`, the Entra tenant ids whose activities it answers.
          For the example above, include `auth.example.com` and any separate
          token host alongside the Teams hosts in `network.bridge.hosts`.

          Do NOT put secrets here, `POSTGRES_URL`, `OIDC_CLIENT_SECRET`, and
          `TEAMS_APP_PASSWORD` belong in `credentials`.
        '';
      };

      credentials = mkOption {
        type = types.attrsOf secretPath;
        default = { };
        example = {
          POSTGRES_URL = "/run/secrets/hivegent-bridge-postgres-url";
          OIDC_CLIENT_SECRET = "/run/secrets/hivegent-bridge-oidc-client-secret";
          TEAMS_APP_PASSWORD = "/run/secrets/hivegent-bridge-teams-app-password";
        };
        description = "Secret files of the bridge, read as the credentials `hivegent-bridge.<NAME>`.";
      };
    };
  };

  config = lib.mkMerge [
    {
      settings = {
        data_dir = lib.mkDefault dataDir;
        limits = {
          max_file_size_bytes = lib.mkDefault cfg.limits.maxFileSizeBytes;
          max_collection_size_bytes = lib.mkDefault cfg.limits.maxCollectionSizeBytes;
        };
      };

      web.vhost = import ../vhost.nix {
        inherit lib;
        inherit (cfg.web) docsPath extraConfig;
        inherit (cfg.web) idpOrigins;
        frontend = served "/srv/app" cfg.web.frontend;
        docs = served "/srv/docs" cfg.web.docs;
        enableHsts = cfg.web.hsts;
        upstream = "${backend.host}:${toString backend.port}";
        bridgeUpstream = if cfg.bridge.enable then "${bridge.host}:${toString bridge.port}" else null;
        inherit (cfg.limits) maxFileSizeBytes maxCollectionSizeBytes;
      };

      services = {
        backend = {
          description = "Hivegent backend";
          process.argv = [
            (lib.getExe' cfg.finalPackage "hivegent")
            "serve"
            "--host"
            backend.bind
            "--port"
            (toString backend.port)
          ];
          inherit (cfg) port;
          # It reads the models the fetcher downloaded and never reaches the hub itself.
          environment = environment backend backend.volumes.hivegent-cache.path // {
            HF_HUB_OFFLINE = "1";
            HOME = dataDir;
          };
          configData."config.toml" = configToml;
          volumes = {
            hivegent-data.directory = "hivegent";
            hivegent-models.readOnly = true;
            hivegent-cache = {
              kind = "cache";
              directory = "hivegent";
            };
          };
          workingDirectory = dataDir;
          credentials.files = credentials "hivegent" cfg.credentials;
          # A failed fetch leaves the cached models, and one still missing
          # fails where it is loaded, naming it.
          dependsOn.fetch = {
            condition = "completed";
            required = false;
          };
          healthcheck.path = "/api/v1/health";
          # A server that lost the database connection holding its locks stops
          # itself, a clean exit only `always` restarts.
          restart = "always";
          # Must exceed uvicorn's `timeout_graceful_shutdown` (30s).
          stopTimeout = 45;
          # The document models run in process pools, and torch a thread per core.
          tasksMax = 4096;
        };

        # Downloads the models the configured pipelines and local retrieval
        # load. It reads only the model settings, so it gets no secret but the
        # Hugging Face token and those of plugins, and it reaches neither the
        # data nor the database.
        fetch = {
          description = "Download the models of Hivegent";
          process.argv = [
            (lib.getExe' cfg.finalPackage "hivegent")
            "fetch"
          ];
          type = "oneshot";
          environment = environment fetch fetchCache // {
            # Preparing the weights loads the models, even for a download.
            HIVEGENT_COMPUTE__DEVICE = "cpu";
            HOME = fetchCache;
            HF_TOKEN_PATH = "${fetch.credentials.directory}/hivegent-fetch.HF_TOKEN";
          };
          configData."config.toml" = configToml;
          volumes = {
            hivegent-models = { };
            hivegent-fetch-cache = {
              kind = "cache";
              directory = "hivegent-fetch";
            };
          };
          workingDirectory = fetchCache;
          credentials.files =
            credentials "hivegent" (lib.filterAttrs (name: _: lib.hasPrefix "PLUGINS__" name) cfg.credentials)
            // lib.optionalAttrs (cfg.hfToken != null) { "hivegent-fetch.HF_TOKEN" = cfg.hfToken; };
          tasksMax = 4096;
        };
      };
    }

    (lib.mkIf cfg.bridge.enable {
      services.bridge = {
        description = "Hivegent chat bridge";
        process.argv = [ (lib.getExe cfg.bridge.package) ];
        port = cfg.bridge.port;
        environment = {
          HOME = bridge.volumes.bridge.path;
          NODE_ENV = "production";
          BRIDGE_CONFIG_FILE = bridge.configData."config.json".path;
        };
        configData."config.json".file = jsonFormat.generate "config.json" (
          cfg.bridge.settings
          // {
            backendUrl = backend.url;
            host = bridge.bind;
            inherit (bridge) port;
            # Containers reach the backend over a network of the two alone.
            privateBackend = container;
          }
        );
        volumes.bridge.directory = "hivegent-bridge";
        workingDirectory = bridge.volumes.bridge.path;
        credentials.files = credentials "hivegent-bridge" cfg.bridge.credentials;
        # It answers through the backend, which may still be booting, so it starts after it without requiring it.
        dependsOn.backend.required = false;
        # Must exceed the graceful shutdown window.
        stopTimeout = 15;
        tasksMax = 256;
      };
    })
  ];
}
