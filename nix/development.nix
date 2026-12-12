# The development environment: the dev shell, and the stack of `hivegent/dev.nix`
# as the process-compose app `hivegent`, with the services of services-flake
# and the dev server of the frontend.
{
  inputs,
  lib,
  flake-parts-lib,
  ...
}:
{
  imports = [ inputs.process-compose.flakeModule ];

  perSystem =
    { pkgs, config, ... }:
    let
      searchPort = 8888;

      # The stack of process-compose, searching with its SearXNG.
      stack =
        (lib.evalModules {
          class = "deployStack";
          modules = [
            ./hivegent/module.nix
            ./hivegent/dev.nix
            (flake-parts-lib.importApply ./hivegent/packages.nix config.packages)
            { settings.tools.search_url = "http://127.0.0.1:${toString searchPort}"; }
          ];
          specialArgs = {
            target = "process-compose";
            inherit pkgs;
          };
        }).config;
    in
    {
      devShells.default = pkgs.callPackage ./shell.nix {
        treefmt = config.treefmt.build.wrapper;
        inherit (config.packages) hivegent backend;
        configFile = stack.services.backend.configData."config.toml".path;
      };

      process-compose.hivegent = {
        imports = [
          inputs.services-flake.processComposeModules.default
        ];
        services.postgres.db = {
          enable = true;
          package = pkgs.postgresql_18;
          extensions = ext: [ ext.pgvector ];
          initialDatabases = [ { name = "hivegent"; } ];
          listen_addresses = "";
          socketDir = "data/db";
        };
        # The HTML interface stays on beside the JSON API the backend reads, so
        # engine results can be checked in a browser.
        services.searxng.search = {
          enable = true;
          port = searchPort;
          settings = import ./hivegent/searxng.nix // {
            search.formats = [
              "html"
              "json"
            ];
          };
        };
        settings.processes = import ./deploy/process-compose.nix lib stack.services // {
          # The SPA's startup fetches wait for a ready backend.
          frontend = {
            depends_on.backend.condition = "process_healthy";
            command = "exec ${lib.getExe' pkgs.nodejs "npm"} --prefix frontend run dev";
          };
        };
      };
    };
}
