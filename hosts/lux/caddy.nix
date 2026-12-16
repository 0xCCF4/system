{ lib
, self
, config
, noxa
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

      hostAddress6 = luxAddr6For "fc00::/64" "caddy-veth-host";

      anubisEd25519KeyIdentifier = noxa.lib.secrets.computeIdentifier {
        module = "anubis";
        ident = "ed25519-key";
        hosts = [ "lux" ];
      };
      anubisEd25519KeySecret = config.age.secrets.${anubisEd25519KeyIdentifier};

      # Every anubis-<routeName> systemd unit that needs the signing key
      # (see LoadCredential wiring below).
      anubisRouteNames = builtins.attrNames
        (filterAttrs (_: route: route.anubis.enable) config.mine.services.caddyProxy.routes);
    in
    {
      age.generators.hex64 = { pkgs, ... }: "${pkgs.openssl}/bin/openssl rand -hex 32";

      noxa.secrets.def = [
        {
          ident = "ed25519-key";
          module = "anubis";
          hosts = [ "lux" ];
          generator.script = "hex64";
        }
      ];

      age.secrets.${anubisEd25519KeyIdentifier}.name = "anubis-ed25519-key";

      # wireguard routes (mine.services.caddyProxy.routes.*.wireguardNetworks) via its ULA
      mine.guestUla.containers = [ "caddy" ];

      # The fleet reaches every public service through the tunnel: its hosts resolve
      # the public names to the caddy container's ULA (instead of the public address)
      mine.services.caddyProxy.publicOnWireguard = [ "cloud-admin" ];

      # (caddy chowns it inside the container, LogsDirectory)
      systemd.tmpfiles.rules = [ "d /var/log/containers/caddy 0750 root root -" ];

      # certificates for the vhosts, set up in the container below
      mine.acme.containers.caddy = { };

      containers.caddy = {
        autoStart = true;
        privateNetwork = true;
        inherit hostAddress6;
        localAddress6 = luxAddr6For luxPublicNetwork6 "caddy";
        ephemeral = true;
        inherit specialArgs;

        bindMounts.caddyData = {
          hostPath = "/persist/data/caddy";
          mountPoint = "/var/lib/caddy";
          isReadOnly = false;
        };

        # the access logs survive container restarts (/var/log is persisted)
        bindMounts.logs = {
          hostPath = "/var/log/containers/caddy";
          mountPoint = "/var/log/caddy";
          isReadOnly = false;
        };

        bindMounts.anubisEd25519Key = {
          hostPath = anubisEd25519KeySecret.path;
          mountPoint = "/run/secrets/anubis-ed25519-key";
          isReadOnly = true;
        };

        config = { pkgs, ... }: {
          imports = [
            (import ./container-common.nix { inherit (config.system) stateVersion; inherit (config.time) timeZone; inherit hostAddress6; })
            # port 80 is not geo-blocked: plain HTTP sites may only redirect or send fixed
            # text (staticPlainHttp, no upstream behind it); the HTTPS sites get caddy's
            # automatic redirect
            ({ config, lib, ... }: {
              options.mine.caddy.staticPlainHttp = lib.mkOption {
                type = lib.types.listOf lib.types.str;
                default = [ ];
                description = "Plain HTTP vhosts (http://...) that only answer with fixed text (e.g. the connectivity check).";
              };
              config.assertions = lib.mapAttrsToList
                (name: vhost: {
                  assertion = !(lib.hasPrefix "http://" vhost.hostName)
                    || lib.hasInfix "redir https://" vhost.extraConfig
                    || (lib.elem vhost.hostName config.mine.caddy.staticPlainHttp
                      && !(lib.hasInfix "reverse_proxy" vhost.extraConfig)
                      && !(lib.hasInfix "file_server" vhost.extraConfig));
                  message = "caddy: ${name} serves plain HTTP, port 80 is only for redirects to HTTPS and fixed text (mine.caddy.staticPlainHttp).";
                })
                config.services.caddy.virtualHosts;
            })
            # Certificates: DNS-01 through lego (hosts/lux/acme.nix), caddy itself never
            # requests one (auto_https disable_certs below). Every HTTPS vhost without
            # `tls internal` gets a certificate of its own name, the mta-sts.<mail domain>
            # policy hosts one together. The NixOS caddy module loads it (useACMEHost: tls
            # with the files, group, reload on renewal, ordering after the first order).
            ({ config, lib, ... }:
              let
                needsCert = vhost: !(lib.hasPrefix "http://" vhost.hostName)
                  && !(lib.hasInfix "tls internal" vhost.extraConfig);
                certFor = hostName: if lib.hasPrefix "mta-sts." hostName then "mta-sts.${domain}" else hostName;
                names = map (vhost: vhost.hostName)
                  (lib.filter needsCert (lib.attrValues config.services.caddy.virtualHosts));
              in
              {
                options.services.caddy.virtualHosts = lib.mkOption {
                  type = lib.types.attrsOf (lib.types.submodule ({ config, ... }: {
                    config.useACMEHost = lib.mkDefault (if needsCert config then certFor config.hostName else null);
                  }));
                };

                config.security.acme.certs = lib.mapAttrs
                  (certName: certNames: {
                    domain = if lib.elem certName certNames then certName else lib.head certNames;
                    extraDomainNames = lib.filter
                      (name: name != (if lib.elem certName certNames then certName else lib.head certNames))
                      certNames;
                  })
                  (lib.groupBy certFor names);

                config.assertions = lib.mapAttrsToList
                  (name: vhost: {
                    assertion = !(needsCert vhost) || vhost.useACMEHost != null;
                    message = "caddy: ${name} is an HTTPS vhost without a certificate (useACMEHost), caddy requests none itself.";
                  })
                  config.services.caddy.virtualHosts;
              })
            # Bitwarden clients send their access token in the query (websocket), it does
            # not belong in the access logs (vhosts with an own logFormat keep it)
            ({ lib, ... }: {
              options.services.caddy.virtualHosts = lib.mkOption {
                type = lib.types.attrsOf (lib.types.submodule ({ config, ... }: {
                  logFormat = lib.mkDefault ''
                    output file /var/log/caddy/access-${lib.replaceStrings [ "/" " " ] [ "_" "_" ] config.hostName}.log
                    format filter {
                      request>uri query {
                        replace access_token REDACTED
                      }
                    }
                  '';
                }));
              };
            })
          ];

          services.caddy = {
            enable = true;
            # The certificates come from lego (DNS-01, hosts/lux/acme.nix, P-384 keys), caddy
            # requests none: a vhost without one fails its TLS handshakes instead of falling
            # back to an HTTP-01/TLS-ALPN order. The HTTP -> HTTPS redirects stay.
            globalConfig = ''
              auto_https disable_certs
            '';
          };

          services.anubis.defaultOptions.settings.ED25519_PRIVATE_KEY_HEX_FILE =
            "%d/anubis-ed25519-key";

          systemd.services = genAttrs
            (map (routeName: "anubis-${routeName}") anubisRouteNames)
            (_: {
              serviceConfig.LoadCredential = "anubis-ed25519-key:/run/secrets/anubis-ed25519-key";
            });

          networking.firewall.allowedTCPPorts = [
            80
            443
          ];
          networking.firewall.allowedUDPPorts = [ 443 ]; # HTTP/3
        };
      };
    };
}
