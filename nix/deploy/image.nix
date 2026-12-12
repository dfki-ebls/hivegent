# The image of one program: its closure linked into the root, the CA bundle,
# the time zones, the nobody user, and the probe of the healthchecks, with no
# shell, no package manager, and no base distribution, while the Compose file
# holds how a service runs it.
# It runs as nobody, and the directories its volumes mount on belong to it, so a
# fresh named volume does too.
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
  # The mount points of the volumes.
  directories ? [ ],
  labels ? { },
}:
let
  owned = lib.escapeShellArgs (map (dir: ".${dir}") directories);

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
    mkdir -p ./tmp ${owned}
    chmod 1777 ./tmp
    ${lib.optionalString (directories != [ ]) "chown 65534:65534 ${owned}"}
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
