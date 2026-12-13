# The deployment of Hivegent, the same on every target: the options an
# operator sets and the services of the schema in `nix/deploy` they make, the
# backend, its model fetcher, the egress proxy of its web tools, the chat
# bridge, and the platform proxy, the only way the fetcher and the bridge reach
# the internet, to the hosts they need. The Caddy site serving the SPA and
# proxying the API is `web.vhost`, which a target serves natively or in a
# service of its own.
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
    egress
    platform
    ;
  container = target == "compose";

  inherit (import ../deploy/types.nix lib target) secretPath;
  egressAcl = import ../egress-acl.nix lib;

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
  cacheDir = backend.volumes.hivegent-cache.path;

  # Shared by the backend and the fetcher, each reading its own copy of the settings.
  environment =
    service:
    import ../environment.nix
    // {
      HF_HOME = cacheDir;
      # Third-party caches stay off the backed-up state.
      XDG_CACHE_HOME = cacheDir;
      TIKTOKEN_CACHE_DIR = "${cacheDir}/tiktoken";
      HIVEGENT_CONFIG_FILE = service.configData."config.toml".path;
    }
    // cfg.environment;

  # The fetcher and the bridge reach the internet through the platform proxy
  # alone, which their HTTP clients read from the environment, Node's `fetch`
  # with `NODE_USE_ENV_PROXY`, and which the `direct` hosts bypass.
  viaPlatform = direct: {
    HTTP_PROXY = platform.url;
    HTTPS_PROXY = platform.url;
    NO_PROXY = lib.concatStringsSep "," direct;
    NODE_USE_ENV_PROXY = "1";
  };

  # The volume of the backend's models and caches, which the fetcher fills.
  cache = {
    kind = "cache";
    directory = "hivegent";
  };
in
{
  _class = "deployStack";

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
      type = tomlFormat.type;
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

        Every endpoint the operator names is reached as `allowedAddresses`
        describes.
      '';
    };

    environment = mkOption {
      type = types.attrsOf types.str;
      default = { };
      description = ''
        Plain environment variables of the backend and the fetcher, such as
        non-secret `HIVEGENT_*` overrides of TOML values.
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

    # No default, so that a host can require it, while a list left undefined
    # is empty elsewhere.
    allowedAddresses = mkOption {
      type = types.listOf types.str;
      example = [
        "192.0.2.10"
        "10.0.0.0/8"
      ];
      description = ''
        Addresses and CIDR ranges of the endpoints the operator configured,
        such as `auth.issuer`, an LLM provider's `base_url`, an MCP server, or
        a source, which the backend may reach besides the services of the
        deployment. A host's backend reaches only loopback and these, while in
        containers its operator proxy reaches public addresses and these
        private ones. The fetcher, the bridge, and the egress proxy of the web
        tools never reach them. Required on a host, `[ ]` for loopback alone.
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

    # Options rather than `settings`, since they decide the services, which the settings name.
    webUrls = {
      allowHosts = mkOption {
        type = types.listOf types.str;
        default = [ ];
        example = [ "*" ];
        description = ''
          Hosts `web_fetch` may open, matching their subdomains too, where `*`
          permits any public page the user or a search named, as
          `security.web_urls.allow_hosts`. Any host runs the egress proxy
          carrying the requests, whose ACL enforces the same.
        '';
      };

      denyHosts = mkOption {
        type = types.listOf types.str;
        default = [ ];
        description = "Hosts `web_fetch` never opens, which win over `allowHosts`, as `security.web_urls.deny_hosts`.";
      };
    };

    fetch.hosts = mkOption {
      type = types.listOf types.str;
      default = [
        "huggingface.co"
        "hf.co"
        "openaipublic.blob.core.windows.net"
      ];
      description = ''
        Hosts the model fetcher reaches through the platform proxy, matching
        their subdomains too, by default the Hugging Face hub with its CDNs and
        the tokenizer files of tiktoken. Add the hosts a plugin downloads from.
      '';
    };

    platform.port = mkOption {
      type = types.port;
      default = 4751;
      description = ''
        Port of the platform proxy, which carries the requests of the fetcher
        and the bridge to the hosts of `fetch.hosts` and `bridge.hosts`
        alone, and refuses private addresses.
      '';
    };

    egress = {
      enable = mkOption {
        type = types.bool;
        readOnly = true;
        default = cfg.webUrls.allowHosts != [ ];
        defaultText = lib.literalMD "whether `webUrls` allows a host";
        description = "Whether the egress proxy runs, which carries the requests of `web_fetch` alone.";
      };

      package = mkOption {
        type = types.package;
        description = "Smokescreen, which every proxy of the deployment runs. Defaults to the one the hivegent flake builds.";
      };

      port = mkOption {
        type = types.port;
        default = 4750;
        description = "Port of the egress proxy, Smokescreen's own by default.";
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
        type = jsonFormat.type;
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

          Do NOT put secrets here, `POSTGRES_URL`, `OIDC_CLIENT_SECRET`, and
          `TEAMS_APP_PASSWORD` belong in `credentials`.
        '';
      };

      hosts = mkOption {
        type = types.listOf types.str;
        default = [
          "botframework.com"
          "login.microsoftonline.com"
          "graph.microsoft.com"
          "smba.trafficmanager.net"
        ]
        ++ lib.optional (cfg.bridge.settings ? oidc.issuer) (
          egressAcl.hostOf cfg.bridge.settings.oidc.issuer
        );
        defaultText = lib.literalMD "the hosts of Microsoft's Bot Framework and Entra ID, and that of `settings.oidc.issuer`";
        description = ''
          Hosts the bridge reaches through the platform proxy, matching their
          subdomains too, which a chat platform other than Teams extends.
        '';
      };

      directHosts = mkOption {
        type = types.listOf types.str;
        default = [ ];
        example = [ "auth.internal" ];
        description = ''
          Hosts the bridge reaches directly instead of through the platform
          proxy, besides the services it depends on, such as an identity
          provider on a private address it may reach.
        '';
      };

      environment = mkOption {
        type = types.attrsOf types.str;
        default = { };
        description = "Plain environment variables of the bridge.";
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
        security = {
          web_urls = {
            allow_hosts = lib.mkIf (cfg.webUrls.allowHosts != [ ]) cfg.webUrls.allowHosts;
            deny_hosts = lib.mkIf (cfg.webUrls.denyHosts != [ ]) cfg.webUrls.denyHosts;
          };
          egress_proxy_url = lib.mkIf cfg.egress.enable (lib.mkDefault egress.url);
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
          image = "backend";
          port = cfg.port;
          # It reads the models the fetcher downloaded and never reaches the hub itself.
          environment = {
            HF_HUB_OFFLINE = "1";
            HOME = dataDir;
          }
          // environment backend;
          configData."config.toml" = configToml;
          volumes = {
            hivegent-data.directory = "hivegent";
            hivegent-cache = cache;
          };
          workingDirectory = dataDir;
          credentials.files = credentials "hivegent" cfg.credentials;
          dependsOn = {
            egress = lib.mkIf cfg.egress.enable { };
            # A failed fetch leaves the cached models, and one still missing
            # fails where it is loaded, naming it.
            fetch = {
              condition = "completed";
              required = false;
            };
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
          image = "backend";
          type = "oneshot";
          dependsOn.platform = { };
          environment =
            viaPlatform [ ]
            // environment cfg.services.fetch
            // {
              HOME = cacheDir;
              HF_TOKEN_PATH = "${cfg.services.fetch.credentials.directory}/hivegent-fetch.HF_TOKEN";
            };
          configData."config.toml" = configToml;
          volumes.hivegent-cache = cache;
          workingDirectory = cacheDir;
          credentials.files =
            credentials "hivegent" (lib.filterAttrs (name: _: lib.hasPrefix "PLUGINS__" name) cfg.credentials)
            // lib.optionalAttrs (cfg.hfToken != null) { "hivegent-fetch.HF_TOKEN" = cfg.hfToken; };
          tasksMax = 4096;
        };

        # The SSRF-safe proxy of the web tools, which refuses private
        # addresses and every host the web policy of the settings does not allow.
        egress = lib.mkIf cfg.egress.enable {
          imports = [ ./smokescreen.nix ];
          description = "Egress proxy of Hivegent's web tools";
          inherit (cfg.egress) port;
          smokescreen = {
            inherit (cfg.egress) package;
          }
          // egressAcl.acl cfg.webUrls;
        };

        # Carries the downloads of the fetcher and the requests of the bridge,
        # which have no route to the internet of their own.
        platform = {
          imports = [ ./smokescreen.nix ];
          description = "Proxy of the downloads and requests of Hivegent's services";
          inherit (cfg.platform) port;
          smokescreen = {
            inherit (cfg.egress) package;
            allowHosts = egressAcl.globs (cfg.fetch.hosts ++ lib.optionals cfg.bridge.enable cfg.bridge.hosts);
          };
        };
      };
    }

    (lib.mkIf cfg.bridge.enable {
      services.bridge = {
        description = "Hivegent chat bridge";
        process.argv = [ (lib.getExe cfg.bridge.package) ];
        image = "bridge";
        port = cfg.bridge.port;
        # The chat platforms are public, and the services it depends on are not proxied.
        environment =
          viaPlatform (
            lib.concatMap (name: [ cfg.services.${name}.host ] ++ cfg.services.${name}.container.aliases) (
              lib.attrNames bridge.dependsOn
            )
            ++ cfg.bridge.directHosts
          )
          // {
            HOME = bridge.volumes.bridge.path;
            NODE_ENV = "production";
            BRIDGE_CONFIG_FILE = bridge.configData."config.json".path;
          }
          // cfg.bridge.environment;
        configData."config.json".text = lib.toJSON (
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
        dependsOn = {
          backend.required = false;
          platform = { };
        };
        # Must exceed the graceful shutdown window.
        stopTimeout = 15;
        tasksMax = 256;
      };
    })
  ];
}
