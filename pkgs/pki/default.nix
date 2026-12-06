{ lib
, python3Packages
, openssl
, age
, nix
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
    (lib.makeBinPath [ openssl.bin age nix ])
  ];

  meta.mainProgram = "pki";
}
