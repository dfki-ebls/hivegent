# A service module running Smokescreen, imported into a service of the
# deployment, with its config and egress ACL as plain values in YAML.
# The proxy refuses every host the ACL does not allow, and the default rule
# applies to every client, since only client certificates would name a role.
{
  lib,
  config,
  pkgs,
  ...
}:
let
  inherit (lib) mkOption types;
  cfg = config.smokescreen;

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

    acl = mkOption {
      type = types.attrsOf types.anything;
      default = { };
      description = "Rules of the ACL, over its default rule enforcing an empty allow list.";
    };

    settings = mkOption {
      type = types.attrsOf types.anything;
      default = { };
      description = "Further settings of the config, besides the address, the port, and the ACL.";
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
      "acl.yaml".text = lib.toJSON (
        {
          version = "v1";
          services = [ ];
          default = {
            name = "default";
            project = "default";
            action = "enforce";
          };
        }
        // cfg.acl
      );
      "config.yaml".format = yaml;
      "config.yaml".text = lib.toJSON (
        cfg.settings
        // {
          ip = config.bind;
          inherit (config) port;
          allow_missing_role = true;
          acl_file = config.configData."acl.yaml".path;
        }
      );
    };
    tasksMax = 256;
  };
}
