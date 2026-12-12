# The Smokescreen ACL of Hivegent's web tools from its `webUrls`, so a
# host it denies is refused even by a client that skips the app's own check,
# and an empty allow list refuses every host. A host matches its subdomains
# too, as in the app's URL policies.
lib: rec {
  # The hosts and their subdomains, as the lists of an ACL name them.
  globs = lib.concatMap (host: [ host ] ++ lib.optional (!lib.hasInfix ":" host) "*.${host}");

  acl =
    { allowHosts, denyHosts }:
    let
      # Denying `*` denies every host, as an enforced policy that allows none.
      allowed = if lib.elem "*" denyHosts then [ ] else allowHosts;
    in
    {
      default = {
        name = "web";
        project = "hivegent";
        action = if lib.elem "*" allowed then "open" else "enforce";
      };
      # The global deny list wins over the global allow list.
      global_allow_list = globs (lib.remove "*" allowed);
      global_deny_list = globs (lib.remove "*" denyHosts);
    };
}
