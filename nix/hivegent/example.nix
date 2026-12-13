# The example stack of `nix build .#compose-hivegent`: Hivegent with the upstream
# images of PostgreSQL with pgvector as `db`, the identity provider Rauthy as
# `auth`, and SearXNG as `search`, the web search of the web tools, signing in
# at http://localhost:8080 on loopback.
# An inference server with an OpenAI-compatible API on the Docker host serves the models.
# It ships no secret: Compose refuses to start until the operator generated the
# files of `secrets/`, as the setup guide shows.
# Each upstream container runs as the unprivileged user its image owns its
# data under.
{
  lib,
  config,
  pkgs,
  ...
}:
let
  issuer = "http://auth.localhost:8081";
  gateway = "host.docker.internal";
  inherit (config.services) egress search;
  searchEnabled = config.network.web.enable;
in
{
  _class = "deployStack";

  web.idpOrigins = [ issuer ];

  # Only the inference server runs outside the stack, on the host gateway.
  network = {
    operator = {
      internal = [ "auth" ] ++ lib.optional searchEnabled "search";
      external = [ gateway ];
      privateRanges = [
        "10.0.0.0/8"
        "172.16.0.0/12"
        "192.168.0.0/16"
      ];
    };
    web.allowHosts = [ "*" ];
  };

  # It holds the password of the role `hivegent`, `HIVEGENT_DB_PASSWORD` of `secrets/db.env`.
  credentials.DB__URL = "./secrets/hivegent.DB__URL";

  settings = {
    # Set to true after accepting the additional terms of use in TERMS.
    accept_terms = lib.mkDefault false;

    llm = {
      default = "qwen";
      aux = "small";
      providers.local = {
        base_url = "http://${gateway}:18000/v1";
        inference_provider = "llama.cpp";
      };
      models = {
        qwen = {
          provider = "local";
          model = "qwen3.8-27b";
          family = "qwen";
          label = "Qwen 3.8 27B";
          reasoning = [
            "low"
            "medium"
            "high"
          ];
          # Qwen3.8 implements xhigh in place of high.
          reasoning_overrides.high = "xhigh";
          vision = true;
        };
        small = {
          provider = "local";
          model = "qwen3.5-0.8b";
          family = "qwen";
          vision = true;
          chat = false;
        };
      };
    };

    # Validates the tokens Rauthy issues for the SPA and the bridge bot, with
    # the issuer exactly as Rauthy names it, trailing slash included.
    auth = {
      issuer = "${issuer}/auth/v1/";
      audience = [
        "hivegent-spa"
        "hivegent-bot"
      ];
      service_client_id = "hivegent-bot";
    };

    tools.search_url = lib.mkIf searchEnabled search.url;
  };

  services = {
    backend.dependsOn.db.condition = "healthy";
    operator = lib.mkIf (lib.elem gateway config.network.operator.external) {
      container.extraHosts.${gateway} = "host-gateway";
    };
    # The bridge keeps its state in `db` and gets its token from `auth`.
    bridge = lib.mkIf config.bridge.enable {
      dependsOn = {
        db.condition = "healthy";
        auth = { };
      };
    };

    # Bootstraps as the superuser, so the init script can install the
    # untrusted `vector` extension, while the backend connects as `hivegent`.
    db = {
      description = "PostgreSQL with pgvector";
      image = "pgvector/pgvector:0.8.7-pg18";
      container.user = "999:999";
      port = 5432;
      # `POSTGRES_PASSWORD` and `HIVEGENT_DB_PASSWORD`.
      environmentFile = "./secrets/db.env";
      environment = {
        POSTGRES_USER = "postgres";
        POSTGRES_DB = "hivegent";
      };
      configData."init.sql" = {
        path = "/docker-entrypoint-initdb.d/init.sql";
        file = pkgs.writeText "init.sql" ''
          -- The unprivileged role the backend connects as, owning the database
          -- so that its migrations create the schema.
          \getenv password HIVEGENT_DB_PASSWORD
          CREATE ROLE hivegent LOGIN PASSWORD :'password';
          ALTER DATABASE hivegent OWNER TO hivegent;
          -- pgvector is untrusted, so only a superuser installs it.
          CREATE EXTENSION IF NOT EXISTS vector;
        '';
      };
      volumes = {
        # PostgreSQL 18 keeps its cluster in a directory of its version below it.
        db-data.directory = "postgresql";
        # The socket and the lock file.
        db-run = {
          kind = "runtime";
          directory = "postgresql";
        };
      };
      healthcheck = {
        command = [
          "pg_isready"
          # The TCP listener alone, since the entrypoint's init bootstrap serves the socket only.
          "-h"
          "127.0.0.1"
          "-U"
          "postgres"
          "-d"
          "hivegent"
        ];
        interval = 5;
      };
    };

    auth = {
      description = "Rauthy, the identity provider";
      image = "ghcr.io/sebadob/rauthy:0.35.2";
      container = {
        user = "10001:10001";
        # Loopback alone, since the demo serves plain HTTP.
        publish = [ "127.0.0.1:8081" ];
        # A *.localhost URL resolves to loopback in the browser, while the
        # backend reaches it by this name, on the same port.
        aliases = [ "auth.localhost" ];
      };
      port = 8081;
      # `ENC_KEYS`, `ENC_KEY_ACTIVE`, `HQL_SECRET_RAFT`, and `HQL_SECRET_API`.
      environmentFile = "./secrets/auth.env";
      environment = {
        LISTEN_SCHEME = "http";
        LISTEN_PORT_HTTP = "8081";
        PUB_URL = "auth.localhost:8081";
        PROXY_MODE = "false";
        # The demo serves plain HTTP.
        HQL_INSECURE_COOKIE = "true";
        # A single node of the embedded Hiqlite database.
        HQL_NODE_ID = "1";
        HQL_NODES = "1 localhost:8100 localhost:8200";
        RP_ID = "auth.localhost";
        RP_ORIGIN = issuer;
        RP_NAME = "Hivegent SSO";
      };
      volumes.auth-data = {
        directory = "rauthy";
        path = "/app/data";
      };
    };

    # Queries the search engines for the agent.
    search = lib.mkIf searchEnabled {
      description = "SearXNG, the web search of the agent";
      image = "searxng/searxng:2026.12.11-810901eb5";
      container.user = "977:977";
      port = 8080;
      # Its engines are reached through `egress`, which allows every public host here.
      dependsOn.egress = { };
      # `SEARXNG_SECRET`, which signs cookies the JSON API never hands out.
      environmentFile = "./secrets/search.env";
      configData."settings.yml" = {
        path = "/etc/searxng/settings.yml";
        file = (pkgs.formats.yaml { }).generate "settings.yml" (
          import ./searxng.nix
          // {
            use_default_settings = true;
            outgoing.proxies."all://" = [ egress.url ];
            server = {
              limiter = false;
              public_instance = false;
            };
          }
        );
      };
      volumes.search-cache = {
        kind = "cache";
        directory = "searxng";
      };
    };
  };
}
