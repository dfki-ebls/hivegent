# The systemd target of the deployment schema: the `systemd.services` entries of
# a NixOS configuration for every service of a stack, each confined to a root
# holding only the closure of the unit, its volumes, its credentials, and the
# files resolving names, so it sees no other part of the host, and sandboxed
# alike, so a service gains only what the options of the schema grant.
#
# A service reaches its `allowedAddresses`, such as the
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
  hostFiles =
    service:
    [
      "-/etc/hosts"
      "-/etc/localtime"
      # HTTP clients with trust_env disabled ignore SSL_CERT_FILE.
      "${caBundle}:/etc/ssl/certs/ca-certificates.crt"
    ]
    ++ (
      if service.hostResolver then
        [
          "-/etc/nsswitch.conf"
          "-/etc/resolv.conf"
          "-/run/nscd:/var/run/nscd"
        ]
      else
        [ "${pkgs.writeText "nsswitch.conf" "hosts: files\n"}:/etc/nsswitch.conf" ]
    );

  unitsOf = map (dep: "${prefix}${dep}.service");

  unit =
    name: service:
    let
      dependencies = lib.partition (dep: service.dependsOn.${dep}.required) (
        lib.filter (dep: services ? ${dep}) (lib.attrNames service.dependsOn)
      );
      online = lib.optional service.internet "network-online.target";
      volumes = lib.partition (volume: volume.readOnly) (lib.attrValues service.volumes);
      directories =
        kind: lib.catAttrs "directory" (lib.filter (volume: volume.kind == kind) volumes.wrong);
    in
    {
      inherit (service) description;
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

      serviceConfig = hardening // {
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

        LoadCredential = lib.mapAttrsToList (
          credential: path: "${credential}:${path}"
        ) service.credentials.files;

        DynamicUser = true;
        User = lib.mkDefault "${prefix}${name}";
        StateDirectory = directories "state";
        CacheDirectory = directories "cache";
        RuntimeDirectory = directories "runtime";
        # Only the writer manages directory ownership.
        BindReadOnlyPaths = hostFiles service ++ lib.catAttrs "path" volumes.right;

        # The proxies enumerate local interfaces to reject connections to themselves.
        RestrictAddressFamilies = [
          "AF_INET"
          "AF_INET6"
          "AF_UNIX"
        ]
        ++ lib.optional service.internet "AF_NETLINK";
        SocketBindAllow = lib.optional (service.port != null) "tcp:${toString service.port}";
        IPAddressAllow = lib.optional service.loopback "localhost" ++ service.allowedAddresses;
        IPAddressDeny =
          if service.internet then
            reservedAddresses ++ lib.optional (!service.loopback) "localhost" ++ service.deniedAddresses
          else
            "any";
      };
    };

  addresses = lib.mapAttrs (_: service: {
    inherit (service) allowedAddresses deniedAddresses;
  }) services;
in
{
  services = lib.mapAttrs' (
    name: service: lib.nameValuePair "${prefix}${name}" (unit name service)
  ) services;

  check = pkgs.runCommand "${prefix}addresses" { policies = lib.toJSON addresses; } ''
    ${pkgs.python3.interpreter} - <<'PY'
    import json
    import os
    from ipaddress import ip_network

    for service, policy in json.loads(os.environ["policies"]).items():
        allowed = [ip_network(ip, strict=False) for ip in policy["allowedAddresses"]]
        denied = [ip_network(ip, strict=False) for ip in policy["deniedAddresses"]]

        if any(network.prefixlen == 0 for network in allowed + denied):
            raise ValueError(f"{service} lists a catch-all address range")

        for network in allowed:
            if any(network.overlaps(other) for other in denied):
                raise ValueError(f"{service} allows {network} despite an excluded address")
    PY

    touch $out
  '';
}
