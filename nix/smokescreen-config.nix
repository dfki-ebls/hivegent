# Smokescreen's YAML config on loopback, refusing every host its egress ACL
# `acl` does not allow. The default rule applies to every client, since only
# client certificates would name a role.
{ formats }:
{
  port,
  settings ? { },
  acl,
}:
let
  yaml = formats.yaml { };
in
yaml.generate "smokescreen.yaml" (
  settings
  // {
    ip = "127.0.0.1";
    inherit port;
    allow_missing_role = true;
    acl_file = yaml.generate "smokescreen-acl.yaml" (
      {
        version = "v1";
        services = [ ];
        default = {
          name = "default";
          project = "default";
          action = "enforce";
        };
      }
      // acl
    );
  }
)
