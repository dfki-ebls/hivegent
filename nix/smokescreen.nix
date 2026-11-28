{
  lib,
  buildGoModule,
  fetchFromGitHub,
}:
buildGoModule (finalAttrs: {
  pname = "smokescreen";
  version = "1.0.1";
  src = fetchFromGitHub {
    owner = "stripe";
    repo = "smokescreen";
    tag = "v${finalAttrs.version}";
    hash = "sha256-qVsqoBq3KpeV0ucMwvcrWh7K8uooc9R2vQtatLDUa3g=";
  };
  # Built from the module proxy cache rather than the `vendor/` directory
  # upstream committed, since Go serves no module licenses out of the latter,
  # which `nix/sbom.nix` reads from this same cache.
  vendorHash = "sha256-SQqxFj1WeE3KBWwqiaHSfSCagE4vloJECRCf30RUevs=";
  proxyVendor = true;
  deleteVendor = true;
  excludedPackages = [ "cmd/check_config" ];
  # The proxy never exposes metrics, so the Prometheus client stays out of the
  # binary and thereby out of its SBOM.
  tags = [ "smokescreen_no_prometheus" ];
  # The proxy tests bind loopback listeners inside the Darwin sandbox.
  __darwinAllowLocalNetworking = true;
  # TestInvalidHost asserts on the "no such host" resolver error, which needs a
  # DNS server answering NXDOMAIN, while the Linux sandbox has none and refuses the
  # connection instead.
  checkFlags = [ "-skip=^TestInvalidHost$" ];
  meta = {
    description = "HTTP CONNECT proxy that prevents SSRF";
    homepage = "https://github.com/stripe/smokescreen";
    license = lib.licenses.mit;
    mainProgram = "smokescreen";
  };
})
