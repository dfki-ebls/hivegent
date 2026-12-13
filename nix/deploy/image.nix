# The image of one program: its closure linked into the root, the CA bundle,
# the time zones, the nobody user, and the probe of the healthchecks, with no
# shell, no package manager, and no base distribution, while the Compose file
# holds how a service runs it.
# Each mount point belongs to the service writing the volume.
{
  lib,
  dockerTools,
  runCommand,
  curlMinimal,
  tzdata,
  name,
  tag,
  # Packages linked into the root, the program's among them.
  contents,
  # The program in the root, such as `/bin/caddy`.
  entrypoint,
  port ? null,
  # The uid:gid of the writer by mount point.
  directories ? { },
  labels ? { },
}:
let
  # The binary alone, leaving behind the shell script `curl-config` and its shell.
  probe = runCommand "curl-probe" { } ''
    install -D ${lib.getExe curlMinimal} $out/bin/curl
  '';
in
dockerTools.streamLayeredImage {
  inherit name tag;
  contents = [
    dockerTools.caCertificates
    dockerTools.fakeNss
    tzdata
    probe
  ]
  ++ contents;
  fakeRootCommands = ''
    mkdir -p ./tmp
    chmod 1777 ./tmp
    ${lib.concatStringsSep "\n" (
      lib.mapAttrsToList (path: owner: ''
        mkdir -p ${lib.escapeShellArg ".${path}"}
        chown ${lib.escapeShellArg owner} ${lib.escapeShellArg ".${path}"}
      '') directories
    )}
  '';
  config = {
    User = "65534:65534";
    Entrypoint = [ entrypoint ];
    Env = [
      "SSL_CERT_FILE=/etc/ssl/certs/ca-bundle.crt"
      "NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-bundle.crt"
      "TZDIR=/share/zoneinfo"
    ];
    Labels = labels;
    ExposedPorts = lib.optionalAttrs (port != null) { "${toString port}/tcp" = { }; };
  };
  meta.platforms = lib.platforms.linux;
}
