# Hivegent in containers, rendered by `nix/deploy/compose.nix` with the
# deployment of `module.nix`, adding what a host gets elsewhere:
#
# - `web`, Caddy with the SPA and the handbook of its image, the only service
#   publishing a port, terminating TLS with certificates provisioned outside.
#   It has no admin API and makes no outbound connection, though the network of
#   its published port is not internal.
# - `operator`, a second Smokescreen carrying the backend's traffic to the
#   endpoints the operator configured, since the backend has no route outside,
#   while the web tools keep `egress`, which never reaches those. It has a
#   bridge of its own, and shares a network with the backend and the services
#   it depends on alone, so none of the web tools can connect to it.
#   Direct connections to a database cannot pass an HTTP proxy, so the backend
#   alone gets a route outside with `directDatabases`.
{
  lib,
  config,
  pkgs,
  ...
}:
let
  inherit (lib) mkOption types;
  cfg = config;
  inherit (cfg) settings;
  inherit (cfg.services) operator web;

  # The host of a URL, which the operator proxy allows by name.
  hostOf =
    url:
    let
      parts = lib.match "[A-Za-z][A-Za-z0-9+.-]*://([^/?#@]*@)?(\\[([0-9A-Fa-f:.]+)]|[^][/:?#@]+)(:[0-9]+)?([/?#].*)?" url;
      ipv6 = lib.elemAt parts 2;
    in
    assert lib.assertMsg (
      parts != null
    ) "The URL `${url}` of the settings is not absolute, so its host is unknown.";
    lib.toLower (if ipv6 == null then lib.elemAt parts 1 else ipv6);

  settingsUrls = lib.filter lib.isString (
    [
      (settings.auth.issuer or null)
      (settings.tools.search_url or null)
    ]
    ++ map (provider: provider.base_url or null) (lib.attrValues (settings.llm.providers or { }))
    ++ map (api: api.url or null) (lib.attrValues (settings.apis or { }))
    ++ lib.concatMap (server: [
      (server.url or null)
      (server.oauth.issuer or null)
    ]) (lib.attrValues (settings.mcp_servers or { }))
    ++ map (source: source.url or null) (lib.attrValues (settings.sources or { }))
  );

  # A source may reach hosts besides its URL's.
  sourceHosts = lib.concatMap (source: source.hosts or [ ]) (
    lib.attrValues (settings.sources or { })
  );

  # Checks the Caddyfile and formats it, like the Caddy module of NixOS.
  caddyfmt = toString (
    pkgs.writeShellScript "caddyfmt" ''
      set -eu
      caddyfile=$(mktemp)
      cat > "$caddyfile"
      ${lib.getExe pkgs.caddy} fmt --overwrite "$caddyfile"
      ${lib.getExe pkgs.caddy} adapt --adapter caddyfile --config "$caddyfile" > /dev/null
      cat "$caddyfile"
    ''
  );

  tls = cfg.web.tls != null;
in
{
  _class = "deployStack";

  imports = [ ../deploy/compose.nix ];

  options = {
    web = {
      tls = mkOption {
        type = types.nullOr (
          types.submodule {
            options = {
              certificate = mkOption {
                type = types.str;
                description = "File of the certificate chain in PEM.";
              };
              key = mkOption {
                type = types.str;
                description = "File of the private key in PEM.";
              };
            };
          }
        );
        default = null;
        description = ''
          The certificate Caddy serves HTTPS with on port 8443, renewed outside
          the stack, or `null` to serve plain HTTP on port 8080 behind another
          proxy terminating TLS.
        '';
      };

      publish = mkOption {
        type = types.listOf types.str;
        default = [ "127.0.0.1:8080" ];
        description = "Addresses of the Docker host the web server is published on.";
      };
    };

    directDatabases = mkOption {
      type = types.bool;
      default = (settings.databases or { }) != { };
      defaultText = lib.literalMD "whether `settings` names SQL integrations";
      description = ''
        Whether the backend gets a bridge of its own reaching whatever the
        Docker host reaches, private networks included, since a connection to
        a PostgreSQL server outside the stack, its own or that of an
        integration, is no HTTP request the operator proxy could carry.
        Set it for an external `DB__URL`, which the settings never show, and
        it follows SQL integrations on its own.
        The bridge ends the backend's confinement to the operator proxy.
      '';
    };

    operator = {
      hosts = mkOption {
        type = types.listOf types.str;
        default = lib.unique (map hostOf settingsUrls ++ sourceHosts);
        defaultText = lib.literalMD "the hosts of the URLs and sources of `settings`";
        description = ''
          Hosts the backend reaches through its operator proxy, matching their
          subdomains too, by default those of the issuer, LLM providers, MCP
          servers, sources, OpenAPI integrations, and the search service the settings name.
          A host the issuer's discovery document names, such as that of its
          keys, must be added unless it is one of these.
        '';
      };
    };
  };

  config = {
    settings = {
      security.operator_proxy_url = lib.mkDefault operator.url;
      docs_url = lib.mkIf (cfg.web.docs != null) (lib.mkDefault "${cfg.web.docsPath}/");
    };

    services = {
      backend = {
        dependsOn.operator = { };
        internet = cfg.directDatabases;
      };

      operator = {
        imports = [ ./smokescreen.nix ];
        description = "Proxy of Hivegent's traffic to the endpoints of its operator";
        inherit (cfg.egress) port;
        smokescreen = {
          inherit (cfg.egress) package;
          acl.global_allow_list = (import ../egress-acl.nix lib).globs cfg.operator.hosts;
          settings.allow_ranges = cfg.allowedAddresses;
        };
      };

      web = {
        description = "Hivegent web server";
        process.argv = [
          (lib.getExe pkgs.caddy)
          "run"
          "--adapter"
          "caddyfile"
          "--config"
          web.configData.Caddyfile.path
        ];
        image = "web";
        port = if tls then 8443 else 8080;
        # Caddy keeps nothing, since it neither manages certificates nor saves its config.
        environment = {
          HOME = "/tmp";
          XDG_CONFIG_HOME = "/tmp/caddy";
          XDG_DATA_HOME = "/tmp/caddy";
        };
        configData.Caddyfile.format = caddyfmt;
        configData.Caddyfile.text = ''
          {
            admin off
            persist_config off
            auto_https off
            http_port 8080
            https_port 8443
          }

          ${if tls then "https" else "http"}://:${toString web.port} {
            ${lib.optionalString tls ''
              tls ${web.credentials.directory}/web.tls.crt ${web.credentials.directory}/web.tls.key
            ''}
            ${cfg.web.vhost}
          }
        '';
        credentials.files = lib.optionalAttrs tls {
          "web.tls.crt" = cfg.web.tls.certificate;
          "web.tls.key" = cfg.web.tls.key;
        };
        dependsOn = {
          backend = { };
        }
        // lib.optionalAttrs cfg.bridge.enable { bridge.required = false; };
        # Checks the chain from Caddy to the backend over plain HTTP, since a
        # certificate names a host the check cannot.
        healthcheck = lib.mkIf (!tls) { path = "/api/v1/health"; };
        container.publish = cfg.web.publish;
        tasksMax = 256;
      };
    };
  };
}
