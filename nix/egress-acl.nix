# The Smokescreen ACL of Hivegent's web tools from its `webUrls`, so a
# host it denies is refused even by a client that skips the app's own check,
# and an empty allow list refuses every host. A host matches its subdomains
# too, as in the app's URL policies.
lib: rec {
  # The hosts and their subdomains, as the lists of an ACL name them.
  globs = lib.concatMap (host: [ host ] ++ lib.optional (!lib.hasInfix ":" host) "*.${host}");

  # The host of an absolute URL, which an ACL allows by name.
  hostOf =
    url:
    let
      parts = lib.match "[A-Za-z][A-Za-z0-9+.-]*://([^/?#@]*@)?(\\[([0-9A-Fa-f:.]+)]|[^][/:?#@]+)(:[0-9]+)?([/?#].*)?" url;
      ipv6 = lib.elemAt parts 2;
    in
    assert lib.assertMsg (parts != null) "The URL `${url}` is not absolute, so its host is unknown.";
    lib.toLower (if ipv6 == null then lib.elemAt parts 1 else ipv6);

  # The options of `smokescreen.nix`, where denying `*` denies every host and
  # allowing it every host the deny list does not name.
  acl =
    { allowHosts, denyHosts }:
    let
      allowed = if lib.elem "*" denyHosts then [ ] else allowHosts;
    in
    {
      open = lib.elem "*" allowed;
      # The deny list wins over the allow list.
      allowHosts = globs (lib.remove "*" allowed);
      denyHosts = globs (lib.remove "*" denyHosts);
    };
}
