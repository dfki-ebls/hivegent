# Hivegent in containers, rendered by `nix/deploy/compose.nix` with the
# deployment of `module.nix`, adding what a host gets elsewhere:
#
# - `web`, Caddy with the SPA and the handbook of its image, the only service
#   publishing a port, terminating TLS with certificates provisioned outside.
#   It has no admin API and makes no outbound connection, though the network of
#   its published port is not internal.
# - Outbound access is configured in `network.nix`.
{
  lib,
  config,
  pkgs,
  ...
}:
let
  inherit (lib) mkOption types;
  cfg = config;
  inherit (cfg.services) web;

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
  };

  config = {
    settings.docs_url = lib.mkIf (cfg.web.docs != null) (lib.mkDefault "${cfg.web.docsPath}/");

    services = {
      fetch = {
        image = "backend";
        container.user = "65533:65533";
      };
      bridge = lib.mkIf cfg.bridge.enable { image = "bridge"; };
      backend.image = "backend";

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
        configData.Caddyfile.file = pkgs.writeTextFile {
          name = "Caddyfile";
          text = ''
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
          checkPhase = ''
            ${lib.getExe pkgs.caddy} fmt --overwrite "$out"
            ${lib.getExe pkgs.caddy} adapt --adapter caddyfile --config "$out" > /dev/null
          '';
        };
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
