{ lib
, self
, config
, specialArgs
, luxAddr6For
, luxPublicNetwork6
, ...
}:
with lib;
{
  config =
    let
      domain = self.lib.requireOption "mine.info.domain" config.mine.info.domain;
      hostAddress6 = luxAddr6For "fc00::/64" "pki-veth-host";

      pkiDir = ../../pki;
      rootCertPath = pkiDir + "/root-ca.pem";
      clientCertPath = pkiDir + "/client-ca.pem";
      crlPath = pkiDir + "/crl.pem";
      clientCrlPath = pkiDir + "/client-crl.pem";

      hasBootstrap = builtins.pathExists rootCertPath;
    in
    {
      mine.services.caddyProxy.routes = optionalAttrs hasBootstrap {
        pki = {
          upstream = "[${config.containers.pki.localAddress6}]:8080";
          public = {
            enable = true;
            domain = "pki.${domain}";
          };
        };
      };

      # Static files only: the root cert, the client intermediate cert and
      # one CRL per issuer. These are the AIA caIssuers and CRL distribution
      # points embedded in issued certs. All are signed offline by `pki`
      # (pkgs/pki). No OCSP, no key material on lux.
      containers.pki = mkIf hasBootstrap {
        autoStart = true;
        privateNetwork = true;
        inherit hostAddress6;
        localAddress6 = luxAddr6For luxPublicNetwork6 "pki";
        ephemeral = true;
        inherit specialArgs;

        config = { ... }: {
          imports = [ (import ./container-common.nix { inherit (config.system) stateVersion; inherit (config.time) timeZone; inherit hostAddress6; }) ];

          networking.firewall.allowedTCPPorts = [ 8080 ];

          environment.etc = {
            "pki/root-ca.pem".source = rootCertPath;
          } // optionalAttrs (builtins.pathExists crlPath) {
            "pki/crl.pem".source = crlPath;
          } // optionalAttrs (builtins.pathExists clientCertPath) {
            "pki/client-ca.pem".source = clientCertPath;
          } // optionalAttrs (builtins.pathExists clientCrlPath) {
            "pki/client-crl.pem".source = clientCrlPath;
          };

          services.caddy = {
            enable = true;
            virtualHosts.":8080" = {
              extraConfig = ''
                # public by design: the CA's public material, nothing else
                @public_files path /root-ca.pem /crl.pem /client-ca.pem /client-crl.pem
                handle @public_files {
                  root * /etc/pki
                  file_server
                }
                handle {
                  respond 404
                }
              '';
            };
          };
        };
      };
    };
}
