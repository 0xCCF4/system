{ lib
, python3Packages
, openssl
, age
, nix
, qrencode
, iproute2
}:

# openssl >= 3.5 for ML-DSA
assert lib.versionAtLeast openssl.version "3.5";

python3Packages.buildPythonApplication {
  pname = "pki";
  version = "0.1.0";
  pyproject = true;

  build-system = [ python3Packages.hatchling ];
  src = lib.cleanSource ./.;

  # openssl too: tests/test_openssl_integration.py runs the real binary
  nativeCheckInputs = [ python3Packages.pytestCheckHook openssl.bin ];

  makeWrapperArgs = [
    "--prefix"
    "PATH"
    ":"
    # qrencode and iproute2 (`ip -j addr`) for `pki enroll-phone`
    (lib.makeBinPath [ openssl.bin age nix qrencode iproute2 ])
  ];

  meta.mainProgram = "pki";
}
