# The Compose target of the deployment schema: a module rendering the
# `services` of a stack as a Compose file for Docker and Podman, running each
# in a container of its image, those of the flake or upstream ones.
#
# Every container runs as an unprivileged user on a read-only root without
# capabilities or new privileges, with a private /tmp and its runtime volumes
# in memory of a bounded size, which no option changes.
# Every pair of a service and a dependency shares an internal network of its
# own, so a container reaches only what it depends on, and every network is
# internal but `<service>.internet`, which a service with `internet` joins
# alone, and `ingress`, which a service publishing its port joins, since
# Docker publishes no port of an internal network, so either reaches out.
# A service on no network at all has none.
# `<service>.internet` is a plain bridge that also reaches the private networks
# of the host, so only a proxy that refuses them on its own should join it,
# while any other service with `internet` is not confined to public addresses.
#
# Every value is escaped for Compose, so the file interpolates no variable but
# the tag of the images, and refers to no store path, so it runs wherever the
# images can be pulled.
{
  lib,
  config,
  pkgs,
  ...
}:
let
  inherit (lib) mkOption types;
  inherit (import ./types.nix lib "compose") extendServices secretPath;
  cfg = config;

  containerOptions = {
    image = mkOption {
      type = types.str;
      description = ''
        The image of the containers, the name of an image of the flake or a
        full reference, such as an upstream image.
      '';
    };

    environmentFile = mkOption {
      type = types.nullOr secretPath;
      default = null;
      description = "A file of `KEY=VALUE` lines read at start, which override `environment`.";
    };

    binds = mkOption {
      type = types.attrsOf (
        types.submodule {
          options.readOnly = mkOption {
            type = types.bool;
            default = false;
            description = "Whether the service only reads the path.";
          };
        }
      );
      default = { };
      example = {
        "/run/postgresql" = { };
      };
      description = "Paths of the host the service reaches at the same path, such as the directory of a socket.";
    };

    container = {
      user = mkOption {
        type = types.strMatching "[1-9][0-9]*:[1-9][0-9]*";
        default = "65534:65534";
        example = "999:999";
        description = "The unprivileged uid and gid the container runs as, nobody unless an upstream image owns its paths under another.";
      };

      publish = mkOption {
        type = types.listOf types.str;
        default = [ ];
        example = [ "127.0.0.1:8080" ];
        description = "Addresses of the container host its port is published on, while a service on a host binds loopback alone.";
      };

      aliases = mkOption {
        type = types.listOf types.str;
        default = [ ];
        description = "Further names its dependents reach the container by.";
      };

      extraHosts = mkOption {
        type = types.attrsOf types.str;
        default = { };
        example = {
          "host.docker.internal" = "host-gateway";
        };
        description = "Names the container resolves to addresses, such as the gateway to its host.";
      };
    };
  };

  # Compose interpolates `$` in every value, so the generated ones escape it.
  escape = lib.replaceStrings [ "$" ] [ "$$" ];
  escapeAll =
    value:
    if lib.isString value then
      escape value
    else if lib.isList value then
      map escapeAll value
    else if lib.isAttrs value then
      lib.mapAttrs (_: escapeAll) value
    else
      value;
  nonEmpty = lib.filterAttrs (_: value: value != [ ] && value != { } && value != null);

  # Every pair of a service and a dependency it talks to, unlike one it only
  # waits for to complete, named by the network they share.
  edges = lib.concatLists (
    lib.mapAttrsToList (
      name: service:
      map (dep: [
        name
        dep
      ]) (lib.attrNames (lib.filterAttrs (_: dep: dep.condition != "completed") service.dependsOn))
    ) cfg.services
  );
  edgeName = lib.concatStringsSep "-";
  networksOf = name: map edgeName (lib.filter (lib.elem name) edges);

  # The plain bridges, which a service joins alone so that none reaches another through it.
  outbound = name: "${name}.internet";
  bridged = lib.attrNames (lib.filterAttrs (_: service: service.internet) cfg.services);
  plain = [ "ingress" ] ++ map outbound bridged;

  # Distinct edges and bridges can share a name when services use hyphens or dots.
  byName = lib.groupBy lib.id (map edgeName edges ++ plain);
  clashes = lib.attrNames (lib.filterAttrs (_: names: lib.length names > 1) byName);

  # A config keeps its name when all services using it mount the same file.
  sharedConfigs = lib.zipAttrsWith (_: files: lib.length (lib.unique files) == 1) (
    map (service: lib.mapAttrs (_: configFile: toString configFile.file) service.configData) (
      lib.attrValues cfg.services
    )
  );
  configName = service: file: if sharedConfigs.${file} then file else "${service}-${file}";

  # The volumes kept by the engine, unlike those in memory.
  kept = lib.filterAttrs (_: volume: volume.kind != "runtime");
  mounted =
    service:
    lib.mapAttrsToList (_: volume: "${volume.path}:${tmpfs}") (
      lib.filterAttrs (_: volume: volume.kind == "runtime") service.volumes
    );
  readOnly = value: lib.optionalString value.readOnly ":ro";

  # The memory a tmpfs may take, half of RAM otherwise, while nothing large
  # lands in /tmp, since the backend keeps its temporary files in its data directory.
  tmpfs = "mode=1777,size=64m";

  conditions = {
    started = "service_started";
    healthy = "service_healthy";
    completed = "service_completed_successfully";
  };

  generate =
    name: service:
    let
      networks =
        networksOf name
        ++ lib.optional service.internet (outbound name)
        ++ lib.optional (service.container.publish != [ ]) "ingress";
    in
    nonEmpty (
      escapeAll {
        # The entrypoint of the image is the program.
        command = lib.drop 1 service.process.argv;
        inherit (service) environment;
        env_file = lib.optional (service.environmentFile != null) service.environmentFile;
        working_dir = service.workingDirectory;
        configs = lib.mapAttrsToList (file: value: {
          source = configName name file;
          target = value.path;
        }) service.configData;
        # Mounted under their own names in `/run/secrets`.
        secrets = lib.attrNames service.credentials.files;
        volumes =
          lib.mapAttrsToList (volume: value: "${volume}:${value.path}${readOnly value}") (
            kept service.volumes
          )
          ++ lib.mapAttrsToList (path: value: "${path}:${path}${readOnly value}") service.binds;
        depends_on = lib.mapAttrs (_: dep: {
          condition = conditions.${dep.condition};
          inherit (dep) required;
        }) service.dependsOn;
        networks = lib.genAttrs networks (_: nonEmpty { inherit (service.container) aliases; });
        # Compose's default bridge would reach outside.
        network_mode = if networks == [ ] then "none" else null;
        ports = map (address: "${address}:${toString service.port}") service.container.publish;
        extra_hosts = lib.mapAttrsToList (host: address: "${host}:${address}") service.container.extraHosts;
        healthcheck = lib.mapNullable (check: {
          test = [ "CMD" ] ++ check.command;
          interval = "${toString check.interval}s";
          timeout = "5s";
          start_period = "${toString check.startPeriod}s";
          retries = 5;
        }) service.healthcheck;
        stop_grace_period = "${toString service.stopTimeout}s";
        pids_limit = service.tasksMax;
        # Only daemons come back after an engine restart.
        restart = if service.type == "daemon" then "unless-stopped" else null;
        inherit (service.container) user;
        read_only = true;
        cap_drop = [ "ALL" ];
        security_opt = [ "no-new-privileges:true" ];
        tmpfs = [ "/tmp:${tmpfs}" ] ++ mounted service;
      }
      // {
        image = cfg.images.${service.image} or service.image;
      }
    );

  services = lib.mapAttrs generate cfg.services;

  # The files of the configs, formatted by the build, by config name.
  configFiles = lib.concatMapAttrs (
    name: service:
    lib.mapAttrs' (file: value: lib.nameValuePair (configName name file) value.file) service.configData
  ) cfg.services;

  compose = nonEmpty {
    inherit (cfg) name;
    inherit services;
    networks = lib.genAttrs (lib.concatMap (service: lib.attrNames service.networks or { }) (
      lib.attrValues services
    )) (network: lib.optionalAttrs (!lib.elem network plain) { internal = true; });
    volumes = lib.genAttrs (lib.concatMap (service: lib.attrNames (kept service.volumes)) (
      lib.attrValues cfg.services
    )) (_: { });
    secrets = lib.concatMapAttrs (
      _: service: lib.mapAttrs (_: file: { file = escape file; }) service.credentials.files
    ) cfg.services;
  };
in
{
  _class = "deployStack";

  options = {
    services = extendServices containerOptions;

    name = mkOption {
      type = types.str;
      description = "The name of the Compose project.";
    };

    images = mkOption {
      type = types.attrsOf types.str;
      default = { };
      example = {
        backend = "ghcr.io/dfki-ebls/hivegent/backend:latest";
      };
      description = "The references of the images of the flake by the names services give in `image`.";
    };

    compose = mkOption {
      type = types.package;
      readOnly = true;
      description = "The Compose file of the stack.";
    };
  };

  config.compose =
    assert lib.assertMsg (clashes == [ ])
      "The services of ${cfg.name} give different networks the same name, ${lib.concatStringsSep ", " clashes}, so rename a service.";
    assert lib.assertMsg (
      !lib.hasContext (lib.toJSON compose)
    ) "The Compose file of ${cfg.name} refers to a store path, which only exists where it was built.";
    pkgs.runCommand "${cfg.name}-compose.yaml"
      {
        nativeBuildInputs = [ pkgs.yq-go ];
        # Only the builder sees the store paths, which load_str replaces with their contents.
        compose = lib.toJSON (
          compose
          // lib.optionalAttrs (configFiles != { }) {
            configs = lib.mapAttrs (_: file: { content = toString file; }) configFiles;
          }
        );
        passAsFile = [ "compose" ];
      }
      ''
        {
          echo "# Generated from the Nix flake, do not edit."
          yq --prettyPrint --input-format json --output-format yaml \
            'with(select(has("configs")); (.configs[].content) |= (load_str(.) | sub("\$", "$$$$")))' \
            "$composePath"
        } > $out
      '';
}
