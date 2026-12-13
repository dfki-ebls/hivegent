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
  target,
  ...
}:
let
  inherit (lib) mkOption types;
  cfg = config.smokescreen;

  # Checks and normalizes the addresses of a file at build time, then writes it as YAML.
  writeYaml =
    file: value:
    pkgs.runCommand file
      {
        data = lib.toJSON value;
        passAsFile = [ "data" ];
      }
      ''
        set -o pipefail
        ${pkgs.python3.interpreter} ${normalize} < "$dataPath" | ${lib.getExe pkgs.yq-go} --prettyPrint > "$out"
      '';

  normalize = pkgs.writeText "normalize.py" ''
    import json
    import sys
    from ipaddress import IPv6Address, ip_network

    PRIVATE = [ip_network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")]

    data = json.load(sys.stdin)

    # Smokescreen requires Go's net.IP.String spelling, including mapped IPv4.
    for key in ("global_allow_list", "global_deny_list"):
        if key in data:
            data[key] = [
                str(IPv6Address(host).ipv4_mapped or IPv6Address(host)) if ":" in host else host
                for host in data[key]
            ]

    # Private exceptions must stay within RFC 1918 or IPv6 unique local space.
    if "allow_ranges" in data:
        ranges = [ip_network(value, strict=False) for value in data["allow_ranges"]]

        for network in ranges:
            if not any(network.version == block.version and network.subnet_of(block) for block in PRIVATE):
                raise ValueError(f"{network} is outside private address space")

        data["allow_ranges"] = [str(network) for network in ranges]

    json.dump(data, sys.stdout)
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
        "192.168.0.10"
      ];
      description = "Private IPv4 and unique local IPv6 addresses and CIDRs allowed by the proxy.";
    };
  };

  config = {
    process.argv = [
      (lib.getExe cfg.package)
      "--config-file"
      config.configData."config.yaml".path
    ];
    internet = true;
    configData = {
      "acl.yaml".file = writeYaml "acl.yaml" {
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
      "config.yaml".file = writeYaml "config.yaml" {
        ip = config.bind;
        inherit (config) port;
        allow_missing_role = true;
        acl_file = config.configData."acl.yaml".path;
        allow_ranges = cfg.allowRanges;
        deny_ranges = import ../deploy/reserved-addresses.nix;
      };
    };
    tasksMax = 256;
  }
  // lib.optionalAttrs (target == "compose") {
    image = "ghcr.io/stripe/smokescreen:v${cfg.package.version}";
  };
}
