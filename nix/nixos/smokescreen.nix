# Smokescreen, an SSRF-safe HTTP CONNECT proxy on loopback, which refuses
# loopback, private, and the host's own addresses on its own.
# Hivegent's web tools require it, and Hivegent derives its ACL.
# The kernel backs up its refusal of link-local and private addresses, while
# loopback stays open for its clients.
{
  lib,
  pkgs,
  config,
  ...
}:
let
  cfg = config.services.smokescreen;
  yaml = pkgs.formats.yaml { };
in
{
  options.services.smokescreen = {
    enable = lib.mkEnableOption "the Smokescreen egress proxy";

    package = lib.mkPackageOption pkgs "smokescreen" {
      default = null;
      extraDescription = ''
        Defaults to the Smokescreen package built by the hivegent flake.
      '';
    };

    port = lib.mkOption {
      type = lib.types.port;
      default = 4750;
      description = "Loopback port the proxy listens on, by default Smokescreen's own.";
    };

    url = lib.mkOption {
      type = lib.types.str;
      readOnly = true;
      default = "http://127.0.0.1:${toString cfg.port}";
      description = "URL clients dial to reach the proxy.";
    };

    settings = lib.mkOption {
      inherit (yaml) type;
      default = { };
      example = {
        deny_ranges = [ "10.0.0.0/8" ];
      };
      description = ''
        Smokescreen's YAML config, such as `deny_ranges` or `deny_addresses`,
        while the module sets the listen address.
      '';
    };

    acl = lib.mkOption {
      inherit (yaml) type;
      default = { };
      example = {
        global_allow_list = [ "example.org" ];
      };
      description = ''
        Egress ACL, whose `default` rule applies to every client and refuses
        every host while it allows none. Hivegent derives it from
        `services.hivegent.settings.security.web_urls`.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    systemd.services.smokescreen = {
      description = "Smokescreen SSRF-safe egress proxy";
      wantedBy = [ "multi-user.target" ];
      after = [ "network.target" ];

      serviceConfig = import ./hardening.nix // {
        Type = "exec";
        DynamicUser = true;
        Restart = "on-failure";
        RestartSec = 5;
        ExecStart = "${lib.getExe cfg.package} --config-file ${
          pkgs.callPackage ../smokescreen-config.nix { } { inherit (cfg) port settings acl; }
        }";
        SocketBindAllow = "tcp:${toString cfg.port}";
        IPAddressDeny = import ./private-addresses.nix;
      };

      unitConfig = {
        StartLimitBurst = 5;
        StartLimitIntervalSec = 600;
      };
    };
  };
}
