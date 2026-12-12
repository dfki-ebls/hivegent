# Option types shared by the deployment schema and the stacks built on it.
lib: target: {
  # A secret, kept out of the world-readable store, which a host reads by an absolute path.
  secretPath = lib.types.pathWith {
    inStore = false;
    absolute = if target == "systemd" then true else null;
  };
}
