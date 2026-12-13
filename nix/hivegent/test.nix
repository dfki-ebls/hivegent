# A NixOS VM running the deployment confined, with a local PostgreSQL, the
# egress and platform proxies, and the Caddy site. The backend is a stand-in,
# which checks what the deployment provides: its settings, credentials,
# volumes, the database socket, and the health endpoint Caddy proxies to, while
# the backend's own tests cover the app.
{
  _class = "nixosTest";

  name = "hivegent";

  nodes.machine =
    { lib, pkgs, ... }:
    let
      driver = pkgs.writeTextDir "lib/libcuda.so.1" "stub";
      hivegent =
        pkgs.writers.writePython3Bin "hivegent" { libraries = [ pkgs.python3Packages.psycopg ]; }
          ''
            import http.server
            import os
            import pathlib
            import ssl
            import sys
            import tomllib

            import psycopg

            command = sys.argv[1]

            if command not in ("fetch", "serve"):
                print("usage: hivegent fetch | serve")
                sys.exit(0)

            settings = tomllib.loads(
                pathlib.Path(os.environ["HIVEGENT_CONFIG_FILE"]).read_text()
            )
            models = pathlib.Path(os.environ["HF_HOME"])
            cache = pathlib.Path(os.environ["XDG_CACHE_HOME"])
            driver = pathlib.Path("/run/opengl-driver/lib/libcuda.so.1")
            device = os.environ.get(
                "HIVEGENT_COMPUTE__DEVICE", settings["compute"]["device"]
            )
            bundle = pathlib.Path("/etc/ssl/certs/ca-certificates.crt")
            assert bundle.samefile(os.environ["SSL_CERT_FILE"])
            assert ssl.create_default_context(cafile=bundle).get_ca_certs()

            if command == "fetch":
                assert device == "cpu"
                assert not driver.exists()
                assert os.environ["HTTPS_PROXY"] == "http://127.0.0.2:4751"
                (models / "model").write_text("weights")
                (cache / "fetch").touch()
                sys.exit(0)

            assert device == "cuda"
            assert driver.read_text() == "stub"
            credentials = pathlib.Path(os.environ["CREDENTIALS_DIRECTORY"])
            assert (credentials / "hivegent.LLM__API_KEY").read_text() == "secret"
            assert (models / "model").read_text() == "weights"
            assert os.statvfs(models).f_flag & os.ST_RDONLY
            assert not (cache / "fetch").exists()
            (cache / "backend").touch()
            pathlib.Path(settings["data_dir"], "probe").write_text("written")

            with psycopg.connect("host=/run/postgresql dbname=hivegent") as db:
                db.execute("SELECT 1")


            class Health(http.server.BaseHTTPRequestHandler):
                def do_GET(self) -> None:
                    self.send_response(200 if self.path == "/api/v1/health" else 404)
                    self.end_headers()


            host, port = sys.argv[3], int(sys.argv[5])
            http.server.HTTPServer((host, port), Health).serve_forever()
          '';
    in
    {
      # Exercise the driver links inside confinement without a GPU.
      hardware.nvidia.package = driver;
      hardware.graphics = {
        enable = true;
        package = driver;
      };

      services.postgresql = {
        enable = true;
        extensions = extensions: [ extensions.pgvector ];
      };

      environment.etc."hivegent/llm-api-key".text = "secret";

      # Exercise management before starting the backend and its fetcher.
      systemd.services.hivegent-backend.wantedBy = lib.mkForce [ ];

      services.hivegent = {
        enable = true;
        package = lib.makeOverridable (_: hivegent) { };
        cuda = true;
        postgresql.createLocally = true;
        allowedAddresses = [ ];
        credentials.LLM__API_KEY = "/etc/hivegent/llm-api-key";
        # Runs the egress proxy of web_fetch.
        webUrls.allowHosts = [ "*" ];
        web = {
          enable = true;
          hostName = ":80";
          idpOrigins = [ "https://auth.example.com" ];
        };
      };
    };

  testScript = ''
    machine.wait_for_unit("multi-user.target")
    machine.succeed("test ! -e /var/lib/hivegent-models/model")
    machine.succeed("hivegent-manage export --help")
    machine.succeed("systemctl start hivegent-backend.service")
    machine.wait_for_unit("hivegent-backend.service")
    machine.wait_until_succeeds("curl -fsS http://localhost/api/v1/health", timeout=120)

    # The confined root holds the closure and the volumes, not the host's files.
    pid = machine.succeed("systemctl show -P MainPID hivegent-backend.service").strip()
    machine.fail(f"test -e /proc/{pid}/root/etc/passwd")
    machine.fail(f"test -e /proc/{pid}/root/etc/hivegent")
    machine.succeed(f"test -f /proc/{pid}/root/var/lib/hivegent/probe")

    # The egress proxy refuses private addresses.
    machine.wait_for_unit("hivegent-egress.service")
    machine.wait_for_open_port(4750, addr="127.0.0.4")
    machine.fail("curl -fsS --proxy http://127.0.0.4:4750 http://10.0.0.1/")

    # The fetcher ran through the platform proxy, which refuses hosts outside its list.
    machine.wait_for_unit("hivegent-fetch.service")
    machine.wait_for_unit("hivegent-platform.service")
    machine.fail("curl -fsS --proxy http://127.0.0.2:4751 http://example.com/")

    # A unit allowed that address alone reaches the proxy and no other loopback address.
    curl = machine.succeed("which curl").strip()
    unit = f"systemd-run --wait --collect --pipe -p IPAddressDeny=any -p IPAddressAllow=127.0.0.2 {curl} -sS --max-time 5"
    machine.succeed(f"{unit} --proxy http://127.0.0.2:4751 http://example.com/")
    machine.fail(f"{unit} http://127.0.0.4:4750/")
  '';
}
