# Option types shared by the deployment schema and the stacks built on it.
lib: target: {
  # Merge target options into the common deployService submodule.
  extendServices =
    options:
    lib.mkOption {
      type = lib.types.attrsOf (lib.types.submoduleWith { modules = [ { inherit options; } ]; });
    };

  # A secret, kept out of the world-readable store, which a host reads by an absolute path.
  secretPath = lib.types.pathWith {
    inStore = false;
    absolute = if target == "systemd" then true else null;
  };
}
