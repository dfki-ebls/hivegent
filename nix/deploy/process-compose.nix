# The process-compose target of the deployment schema: the `settings.processes`
# of a process-compose-flake stack for every service of a development stack,
# beside services such as those of services-flake.
#
# The processes run unconfined on the developer's host, in the root of the
# stack, which the relative paths of their volumes resolve against, so the
# target sets no working directory. Their ports and addresses go unchecked.
lib: services:
let
  restart = {
    always = "always";
    on-failure = "on_failure";
    no = "no";
  };

  condition =
    dep:
    {
      started = "process_started";
      healthy = "process_healthy";
      completed = if dep.required then "process_completed_successfully" else "process_completed";
    }
    .${dep.condition};

  process =
    service:
    let
      volumes = lib.mapAttrsToList (_: volume: volume.path) service.volumes;
      inherit (service) healthcheck;
    in
    {
      command = lib.concatStringsSep "\n" (
        lib.optional (volumes != [ ]) "mkdir -p ${lib.escapeShellArgs volumes}"
        ++ [ "exec ${lib.escapeShellArgs service.process.argv}" ]
      );
      inherit (service) environment;
      depends_on = lib.mapAttrs (_: dep: { condition = condition dep; }) service.dependsOn;
      availability = {
        restart = restart.${service.restart};
        backoff_seconds = 5;
      };
      shutdown.timeout_seconds = service.stopTimeout;
    }
    // lib.optionalAttrs (healthcheck != null) {
      readiness_probe = {
        period_seconds = healthcheck.interval;
        timeout_seconds = 5;
        # The start period, then as many retries as Compose gives.
        failure_threshold = healthcheck.startPeriod / healthcheck.interval + 5;
      }
      # A request of the path needs no curl on the host.
      // (
        if healthcheck.path != null then
          {
            http_get = {
              inherit (service) host port;
              inherit (healthcheck) path;
            };
          }
        else
          { exec.command = lib.escapeShellArgs healthcheck.command; }
      );
    };
in
lib.mapAttrs (_: process) services
