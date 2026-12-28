# The TLS client certificates of this host, for the reverse proxy routes that
# ask for one (`mine.services.caddyProxy.routes.<name>.clientCert`).
#
# One certificate per user on each host, issued offline by `pki` (see
# pki/README.md) and encrypted into secrets/host/<host>/mine-tls/ as
# `client-<user>-chain.age`, `client-<user>-key.age` and `client-<user>-p12.age`.
# The secrets have no generator. This module declares the three agenix secrets
# of every listed user, owned by that user, and exposes their paths in
# `mine.tls.clientCert.files.<user>`. The home modules (`home.mine.todoman`,
# `rss`, `vota`, `clientCerts`) take the entry of their own user as their
# defaults, so a user file configures nothing. A consumer opts out by setting
# its own option to null.
{ config
, lib
, noxa
, ...
}:
with lib;
let
  cfg = config.mine.tls.clientCert;

  module = "mine.tls";
  idents = user: {
    chainFile = "client-${user}-chain";
    keyFile = "client-${user}-key";
    p12File = "client-${user}-p12";
  };

  secretPath = ident: config.age.secrets.${
    noxa.lib.secrets.computeIdentifier { inherit ident module; }
  }.path;

  # Paths, not contents: strings, because `types.path` would copy the secret
  # into the Nix store.
  file = description: mkOption {
    type = types.str;
    inherit description;
  };
in
{
  options.mine.tls.clientCert = {
    users = mkOption {
      type = types.listOf types.str;
      default = optionals config.mine.presets.isWorkstation [ "mx" ];
      defaultText = literalExpression ''optionals config.mine.presets.isWorkstation [ "mx" ]'';
      description = ''
        Users of this host that hold a TLS client certificate, one each. For
        every user the host needs the secrets `client-<user>-chain`,
        `client-<user>-key` and `client-<user>-p12` of module `mine.tls` in
        secrets/host/<host>/mine-tls/. They have no generator: issue the
        certificate with `pki` and encrypt the files before the host builds.
      '';
    };

    files = mkOption {
      type = types.attrsOf (types.submodule {
        options = {
          chainFile = file ''
            PEM file: the client leaf followed by the intermediate. For the
            clients that take a PEM chain (vdirsyncer, Newsboat, the vota CLI).
          '';
          keyFile = file "PEM file: the private key of `chainFile`.";
          p12File = file ''
            PKCS#12 bundle for the browser import: leaf, intermediate and key.
            The intermediate is required, otherwise Firefox never offers the
            leaf, so the import refuses a leaf-only bundle.
          '';
        };
      });
      readOnly = true;
      default = genAttrs cfg.users (user: mapAttrs (_: secretPath) (idents user));
      defaultText = literalMD ''
        for each user in `users`: `{ chainFile; keyFile; p12File; }`, the paths
        of the agenix secrets `client-<user>-chain`, `client-<user>-key` and
        `client-<user>-p12` of module `mine.tls`
      '';
      description = ''
        The decrypted certificate files of each user in `users`, keyed by user.
        Each file is readable by its user only.
      '';
    };
  };

  config = mkIf (cfg.users != [ ]) {
    assertions = map
      (user: {
        assertion = config.users.users ? ${user};
        message = "mine.tls.clientCert.users: user ${user} does not exist in users.users, so it cannot own its client certificate.";
      })
      cfg.users;

    noxa.secrets.def = concatMap
      (user: map
        (ident: {
          inherit ident module;
          owner = user;
        })
        (attrValues (idents user)))
      cfg.users;
  };
}
