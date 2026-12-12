# License notices and additional terms shipped in the image.
{
  stdenv,
  linkFarm,
  writeText,
  spdx-license-list-data,
  version,
  license,
  # The name of the image, such as `backend`.
  image,
}:
let
  repo = "https://github.com/dfki-ebls/hivegent";
  doc = "usr/share/doc/hivegent";
  installable = "git+${repo}?ref=refs/tags/v${version}#packages.${stdenv.hostPlatform.system}.image-${image}";
in
linkFarm "hivegent-${image}-notices-${version}" {
  "${doc}/LICENSE" = ../LICENSE;
  "${doc}/TERMS" = ../TERMS;
  "usr/share/licenses" = "${spdx-license-list-data.text}/text";
  "${doc}/NOTICE" = writeText "NOTICE" ''
    Hivegent ${version} is licensed under the ${license.fullName} in LICENSE, with additional terms in TERMS.
    Third-party components and their licenses are listed in the SBOM attested to this image:
      cosign download attestation --platform linux/${stdenv.hostPlatform.go.GOARCH} \
        --predicate-type https://cyclonedx.org/bom ghcr.io/dfki-ebls/hivegent/${image}:${version}
    The SBOM of an image built locally is `nix build '${installable}.sbom'`.
    License texts are in /usr/share/licenses, the *.dist-info directories of the backend, and the web app at /licenses.txt.

    Corresponding source per GPL-3.0 section 6(d) is the repository at tag v${version}, whose lockfiles pin every component:
      ${repo}/tree/v${version}
    LGPL-2.0-only and LGPL-2.1-only libraries are conveyed under GPL-3.0 per section 3 of those licenses.

    List all sources:
      nix derivation show --recursive '${installable}'
    Rebuild from source:
      nix build '${installable}' --option substitute false
  '';
}
