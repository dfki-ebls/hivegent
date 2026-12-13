# The systemd target of the deployment schema: the `systemd.services` entries of
# a NixOS configuration for every service of a stack, each confined to a root
# holding only the closure of the unit, its volumes, its credentials, and the
# files resolving names, so it sees no other part of the host, and sandboxed
# alike, so a service gains only what the options of the schema grant.
#
# A service runs as a dynamic user, so the services sharing a volume share
# its `user`. It reaches loopback and its `allowedAddresses`, such as the
# address of its proxy, which `check` refuses to build when malformed or
# matching every address, since systemd drops such an entry silently.
# Only a service with `internet`, a proxy, reaches public addresses too, and
# it still never reaches a reserved one, which is a blocklist and so a second
# line behind the refusal of the proxy itself, since the public internet has no
# list of its own.
{
  lib,
  pkgs,
  utils,
}:
{
  # The prefix of the unit names, such as the name of the stack.
  prefix,
  # The CA bundle of the host, so services trust the certificate authorities it trusts.
  caBundle,
  services,
}:
let
  # No `MemoryDenyWriteExecute`, since the interpreters and JITs of the
  # services (CPython C extensions, V8) need writable and executable pages.
  hardening = {
    UMask = "0077";
    CapabilityBoundingSet = "";
    AmbientCapabilities = "";
    NoNewPrivileges = true;
    PrivateDevices = true;
    PrivateIPC = true;
    PrivateMounts = true;
    PrivateTmp = true;
    PrivateUsers = true;
    ProtectClock = true;
    ProtectControlGroups = true;
    ProtectHome = true;
    ProtectHostname = true;
    ProtectKernelLogs = true;
    ProtectKernelModules = true;
    ProtectKernelTunables = true;
    ProtectProc = "invisible";
    ProtectSystem = "strict";
    LockPersonality = true;
    RemoveIPC = true;
    RestrictNamespaces = true;
    RestrictRealtime = true;
    RestrictSUIDSGID = true;
    # A unit binds only its own port, `SocketBindAllow`.
    SocketBindDeny = "any";
    RestrictAddressFamilies = [
      "AF_INET"
      "AF_INET6"
      "AF_UNIX"
    ];
    SystemCallArchitectures = "native";
    # Decoder workers cap their own address space (`RLIMIT_AS`), which libc
    # issues as `setrlimit` or `prlimit64`, the only calls allowed back out
    # of `@resources`.
    SystemCallFilter = [
      "@system-service"
      "~@privileged"
      "~@resources"
      "setrlimit"
      "prlimit64"
    ];
    SystemCallErrorNumber = "EPERM";
  };

  reservedAddresses = import ./reserved-addresses.nix;

  # glibc and Go read these to resolve names and the local time, and NixOS
  # resolves users, dynamic ones included, through nscd alone, whose socket
  # glibc finds under /var/run, a link the confined root lacks.
  hostFiles = map (path: "-${path}") [
    "/etc/hosts"
    "/etc/localtime"
    "/etc/nsswitch.conf"
    "/etc/resolv.conf"
    "/run/nscd:/var/run/nscd"
  ];

  unitsOf = map (dep: "${prefix}${dep}.service");
  volumesOf =
    kind: service:
    lib.mapAttrsToList (_: volume: volume.directory) (
      lib.filterAttrs (_: volume: volume.kind == kind) service.volumes
    );
  bindsOf =
    readOnly: service:
    lib.attrNames (lib.filterAttrs (_: bind: bind.readOnly == readOnly) service.binds);

  unit =
    name: service:
    let
      dependencies = lib.partition (dep: service.dependsOn.${dep}.required) (
        lib.filter (dep: services ? ${dep}) (lib.attrNames service.dependsOn)
      );
      online = lib.optional service.internet "network-online.target";
    in
    {
      inherit (service) description path;
      wantedBy = lib.optional (service.type == "daemon") "multi-user.target";
      wants = unitsOf dependencies.wrong ++ online;
      requires = unitsOf dependencies.right;
      after = [ "network.target" ] ++ online ++ unitsOf (dependencies.right ++ dependencies.wrong);

      environment = {
        SSL_CERT_FILE = "${caBundle}";
        NODE_EXTRA_CA_CERTS = "${caBundle}";
        TZDIR = "${pkgs.tzdata}/share/zoneinfo";
      }
      // service.environment;

      confinement = {
        enable = true;
        # The environment and the configuration files belong to the root too.
        fullUnit = true;
      };

      # Gives up after five starts in ten minutes, which the backoff reaches
      # within about two, leaving the unit failed until the operator starts it.
      unitConfig = {
        StartLimitIntervalSec = 600;
        StartLimitBurst = 5;
      };

      serviceConfig =
        hardening
        // {
          Type = if service.type == "daemon" then "exec" else "oneshot";
          RemainAfterExit = service.type == "oneshot";
          ExecStart = utils.escapeSystemdExecArgs service.process.argv;
          Restart = service.restart;
          RestartSec = 5;
          RestartSteps = 5;
          RestartMaxDelaySec = 60;
          TimeoutStopSec = service.stopTimeout;
          TasksMax = service.tasksMax;
          WorkingDirectory = lib.mkIf (service.workingDirectory != null) service.workingDirectory;
          EnvironmentFile = lib.optional (service.environmentFile != null) service.environmentFile;

          LoadCredential = lib.mapAttrsToList (
            credential: path: "${credential}:${path}"
          ) service.credentials.files;
          ImportCredential = service.credentials.imports;

          DynamicUser = true;
          User = if service.user == null then "${prefix}${name}" else service.user;
          StateDirectory = volumesOf "state" service;
          CacheDirectory = volumesOf "cache" service;
          RuntimeDirectory = volumesOf "runtime" service;
          ReadOnlyPaths = lib.mapAttrsToList (_: volume: volume.path) (
            lib.filterAttrs (_: volume: volume.readOnly) service.volumes
          );
          BindPaths = bindsOf false service;
          BindReadOnlyPaths = hostFiles ++ bindsOf true service;

          SocketBindAllow = lib.optional (service.port != null) "tcp:${toString service.port}";
          # Loopback as a whole, since systemd filters addresses and not ports.
          IPAddressAllow = lib.optional service.loopback "localhost" ++ service.allowedAddresses;
          IPAddressDeny =
            if service.internet then
              reservedAddresses ++ lib.optional (!service.loopback) "localhost" ++ service.deniedAddresses
            else
              "any";
        }
        // lib.optionalAttrs (service.devices != [ ]) {
          PrivateDevices = false;
          DevicePolicy = "closed";
          DeviceAllow = service.devices;
        };
    };

  addresses = lib.unique (
    lib.concatMap (service: service.allowedAddresses ++ service.deniedAddresses) (
      lib.attrValues services
    )
  );
in
{
  services = lib.mapAttrs' (
    name: service: lib.nameValuePair "${prefix}${name}" (unit name service)
  ) services;

  check = pkgs.runCommand "${prefix}addresses" { nativeBuildInputs = [ pkgs.ipcalc ]; } ''
    for address in ${lib.escapeShellArgs addresses}; do
      ipcalc -c "$address"

      if [ "$(ipcalc -p --format=value "$address")" = 0 ]; then
        echo "$address matches every address" >&2
        exit 1
      fi
    done

    touch $out
  '';
}
