# The packages of the hivegent flake as the defaults of a deployment, with the
# handbook built for its `web.docsPath`.
packages:
{ lib, config, ... }:
{
  _class = "deployStack";

  package = lib.mkDefault packages.backend;
  network.smokescreen = lib.mkDefault packages.smokescreen;
  bridge.package = lib.mkDefault packages.bridge;
  web.frontend = lib.mkDefault packages.frontend;
  web.docs = lib.mkDefault (packages.docs.override { sitePath = "${config.web.docsPath}/"; });
}
