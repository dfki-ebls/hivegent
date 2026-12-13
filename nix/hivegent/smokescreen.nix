# A service module running Smokescreen, imported into a service of the
# deployment, with its config and egress ACL generated in YAML from typed options.
# The proxy refuses every host the ACL does not allow, and the default rule
# applies to every client, since only client certificates would name a role.
# It also refuses every address of `../deploy/reserved-addresses.nix`, which
# its own defaults only cover in part, unless `allowRanges` names it.
{
  lib,
  name,
  config,
  pkgs,
  ...
}:
let
  inherit (lib) mkOption types;
  cfg = config.smokescreen;

  # The ranges only take CIDR notation, so an address becomes the range of its own.
  cidr =
    address:
    if lib.hasInfix "/" address then
      address
    else
      "${address}/${if lib.hasInfix ":" address then "128" else "32"}";

  yaml = "${lib.getExe pkgs.yq-go} --prettyPrint";

  # Smokescreen requires Go's net.IP.String spelling, including mapped IPv4.
  normalize = pkgs.writeText "normalize-acl.py" ''
    import json
    import sys
    from ipaddress import IPv6Address

    acl = json.load(sys.stdin)

    for key in ("global_allow_list", "global_deny_list"):
        hosts = acl.get(key, [])

        for index, host in enumerate(hosts):
            if ":" in host:
                address = IPv6Address(host)
                hosts[index] = str(address.ipv4_mapped or address)

    json.dump(acl, sys.stdout)
  '';
in
{
  _class = "deployService";

  options.smokescreen = {
    package = mkOption {
      type = types.package;
      description = "Smokescreen, whose release names the upstream image of a container.";
    };

    open = mkOption {
      type = types.bool;
      default = false;
      description = "Whether the proxy allows every host `denyHosts` does not name, instead of the hosts of `allowHosts` alone.";
    };

    allowHosts = mkOption {
      type = types.listOf types.str;
      default = [ ];
      example = [
        "example.com"
        "*.example.com"
      ];
      description = "Globs of the hosts the proxy allows, where `*.example.com` names the subdomains alone.";
    };

    denyHosts = mkOption {
      type = types.listOf types.str;
      default = [ ];
      description = "Globs of the hosts the proxy never allows, which win over `allowHosts`.";
    };

    allowRanges = mkOption {
      type = types.listOf types.str;
      default = [ ];
      example = [
        "10.0.0.0/8"
        "192.0.2.10"
      ];
      description = "IP addresses and CIDR ranges the proxy may reach although they are reserved, such as private ones.";
    };
  };

  config = {
    process.argv = [
      (lib.getExe cfg.package)
      "--config-file"
      config.configData."config.yaml".path
    ];
    # Upstream ships the release of the package as a distroless image.
    image = "ghcr.io/stripe/smokescreen:v${cfg.package.version}";
    internet = true;
    configData = {
      "acl.yaml".format = toString (
        pkgs.writeShellScript "acl-yaml" ''
          set -eo pipefail
          ${pkgs.python3.interpreter} ${normalize} | ${yaml}
        ''
      );
      "acl.yaml".text = lib.toJSON {
        version = "v1";
        services = [ ];
        # The name only labels the logs.
        default = {
          inherit name;
          project = "hivegent";
          action = if cfg.open then "open" else "enforce";
        };
        global_allow_list = cfg.allowHosts;
        global_deny_list = cfg.denyHosts;
      };
      "config.yaml".format = yaml;
      "config.yaml".text = lib.toJSON {
        ip = config.bind;
        inherit (config) port;
        allow_missing_role = true;
        acl_file = config.configData."acl.yaml".path;
        allow_ranges = map cidr cfg.allowRanges;
        deny_ranges = import ../deploy/reserved-addresses.nix;
      };
    };
    tasksMax = 256;
  };
}
