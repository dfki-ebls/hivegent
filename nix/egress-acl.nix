# The Smokescreen ACL of Hivegent's web tools from a `security.web_urls`, so a
# host it denies is refused even by a client that skips the app's own check,
# and an empty allow list refuses every host. A host matches its subdomains
# too, as in the app's URL policies.
lib: webUrls:
let
  denyHosts = webUrls.deny_hosts or [ ];
  # Denying `*` denies every host, as an enforced policy that allows none.
  allowHosts = if lib.elem "*" denyHosts then [ ] else webUrls.allow_hosts or [ ];
  globs = lib.concatMap (host: [
    host
    "*.${host}"
  ]);
in
{
  default = {
    name = "web";
    project = "hivegent";
    action = if lib.elem "*" allowHosts then "open" else "enforce";
  };
  # The global deny list wins over the global allow list.
  global_allow_list = globs (lib.remove "*" allowHosts);
  global_deny_list = globs (lib.remove "*" denyHosts);
}
