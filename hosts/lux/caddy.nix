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
      age.generators.hex64 = { pkgs, ... }: "${getExe pkgs.openssl} rand -hex 32";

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
            # Certificates: `mine.services.caddyProxy.routes.*.cert` decides per vhost.
            # "public" means lego, DNS-01 (hosts/lux/acme.nix). The NixOS caddy module
            # loads its files (useACMEHost: tls with the files, group, reload on renewal,
            # ordering after the first order), and the mta-sts.<mail domain> policy shares
            # one certificate. "self" loads the leaf issued offline by `pki` from
            # mine.services.caddyProxy.selfCertDir. "internal" uses caddy's own CA.
            #
            # For "self": issue with `pki issue <name> --cn <hostname> --san <hostname>`
            # (pki/README.md), install the leaf followed by pki/root-ca.pem as
            # /persist/data/caddy/pki/<hostname>/cert.pem, and the key as key.pem there
            # (mode 0600, owner caddy). There is no renewal, so issue again and reload.
            # Hand the files to the container's caddy user:
            # `nixos-container run caddy -- chown -R caddy:caddy /var/lib/caddy/pki`.
            # Caddy refuses to start while the files are missing.
            ({ config, lib, ... }:
              let
                # written by mine.services.caddyProxy on the host
                certModeOf = hostName: config.mine.caddy.certMode.${hostName} or "public";
                needsACME = vhost: !(lib.hasPrefix "http://" vhost.hostName)
                  && certModeOf vhost.hostName == "public";
                certFor = hostName: if lib.hasPrefix "mta-sts." hostName then "mta-sts.${domain}" else hostName;
                names = lib.unique (map (vhost: vhost.hostName)
                  (lib.filter needsACME (lib.attrValues config.services.caddy.virtualHosts)));
                anyInternal = lib.any
                  (vhost: certModeOf vhost.hostName == "internal")
                  (lib.attrValues config.services.caddy.virtualHosts);
              in
              {
                options.mine.caddy.certMode = lib.mkOption {
                  type = lib.types.attrsOf (lib.types.enum [ "public" "self" "internal" ]);
                  default = { };
                  description = ''
                    Certificate source per vhost hostname, written by
                    mine.services.caddyProxy on the host. Unlisted hostnames count as
                    "public".
                  '';
                };

                options.services.caddy.virtualHosts = lib.mkOption {
                  type = lib.types.attrsOf (lib.types.submodule ({ config, ... }: {
                    config.useACMEHost = lib.mkDefault (if needsACME config then certFor config.hostName else null);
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

                # A vhost with `cert = "internal"` needs caddy's own issuance.
                # Automatic certificate management is all-or-nothing per server. So the
                # switch that keeps caddy from ordering Let's Encrypt certificates stays
                # off in that case. Loaded certificates are never re-ordered by automatic
                # HTTPS, so "public" and "self" are unaffected.
                config.services.caddy.globalConfig = lib.optionalString (!anyInternal) ''
                  auto_https disable_certs
                '';

                config.assertions = lib.mapAttrsToList
                  (name: vhost: {
                    assertion = !(needsACME vhost) || vhost.useACMEHost != null;
                    message = "caddy: ${name} gets a Let's Encrypt certificate but has no useACMEHost.";
                  })
                  config.services.caddy.virtualHosts;
              })
            # Bitwarden clients send their access token in the query (websocket), it does
            # not belong in the access logs (vhosts with an own logFormat keep it)
            ({ lib, ... }: {
              options.services.caddy.virtualHosts = lib.mkOption {
                type = lib.types.attrsOf (lib.types.submodule ({ config, name, ... }:
                  let
                    # A split vhost is keyed "<hostname>~<listener class>" and gets
                    # its own log file rather than sharing the hostname's.
                    splitSuffix = lib.optionalString (name != config.hostName)
                      "-${lib.last (lib.splitString "~" name)}";
                  in
                  {
                    logFormat = lib.mkDefault ''
                      output file /var/log/caddy/access-${lib.replaceStrings [ "/" " " ] [ "_" "_" ] config.hostName}${splitSuffix}.log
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

          # Whether caddy orders certificates itself (`auto_https`) is decided in
          # the certificate module above. The HTTP -> HTTPS redirects stay either way.
          services.caddy.enable = true;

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
