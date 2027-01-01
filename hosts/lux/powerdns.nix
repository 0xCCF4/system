{ lib
, self
, config
, pkgs
, noxa
, specialArgs
, dns
, luxAddr6For
, luxPublicNetwork6
, ...
}:
with lib;
{
  options.mine.services.powerdns.mailOnlySubdomains = mkOption {
    type = types.listOf types.str;
    default = [ ];
    example = [ "newsletters" ];
    description = ''
      Labels of subdomains that only receive mail: no A/AAAA, but MX, SPF, DKIM and
      MTA-STS like every subdomain. Set by hosts/lux/mailserver.nix (receive-only accounts).
    '';
  };

  options.mine.services.powerdns.mailSubdomains = mkOption {
    type = types.listOf types.str;
    default = [];
    description = "Subdomains that should be included as mail domains.";
  };

  options.mine.services.powerdns.secondaries = mkOption {
    type = types.listOf types.str;
    default = [ ];
    example = [ "64:ff9b::192.0.2.1" "2001:db8::53" ];
    description = ''
      IPv6 addresses of the secondary name servers (IPv4 ones as 64:ff9b::<IPv4>, via the
      NAT64), allowed to AXFR and NOTIFYed. hosts/lux/firewall.nix lets the NOTIFYs out.
      Set in external/private.
    '';
  };

  options.mine.services.powerdns.secondaryNameServers = mkOption {
    type = types.listOf types.str;
    default = [ ];
    example = [ "ns1.example.net." ];
    description = "NS records of the secondaries (besides ns1.<domain>), with the trailing dot. Set in external/private.";
  };

  options.mine.services.powerdns.mailBackup = {
    mode = mkOption {
      type = types.enum [ "standalone" "inboundBackup" "backup" ];
      default = "standalone";
      description = ''
        Role of a backup mail provider for the mail domains:
        - `standalone`: lux alone (MX, SPF, DKIM), no backup provider.
        - `inboundBackup`: the provider additionally as fallback MX (`mx`). Mail can then
          arrive through the provider's filtering instead of lux' (backup MX bypass).
        - `backup`: also outbound through the provider: its servers in the SPF record
          (`spfInclude`, this authorises its whole shared infrastructure) and its DKIM
          selectors delegated (`dkimSelectors` at `dkimSelectorDomain`).
        The provider's names are set in external/private.
      '';
    };
    mx = mkOption {
      type = types.nullOr types.str;
      default = null;
      description = "The provider's fallback MX, with the trailing dot.";
    };
    spfInclude = mkOption {
      type = types.nullOr types.str;
      default = null;
      description = "The provider's SPF record to include (mode `backup`).";
    };
    dkimSelectors = mkOption {
      type = types.listOf types.str;
      default = [ ];
      description = "The provider's DKIM selectors (mode `backup`).";
    };
    dkimSelectorDomain = mkOption {
      type = types.nullOr types.str;
      default = null;
      description = "Domain the provider publishes its DKIM keys under, with the trailing dot.";
    };
  };

  options.mine.services.powerdns.dkimSelector = mkOption {
    type = types.str;
    description = "DKIM selector of dkimPublicKey. Set by hosts/lux/mailserver.nix.";
  };

  options.mine.services.powerdns.dkimPublicKey = mkOption {
    type = types.nullOr types.str;
    default = null;
    description = ''
      Base64 DKIM public key (selector dkimSelector) published for the apex and
      every mail subdomain. Set by hosts/lux/mailserver.nix; null until its
      agenix secret was generated.
    '';
  };

  config =
    let
      domain = self.lib.requireOption "mine.info.domain" config.mine.info.domain;

      hostAddress6 = luxAddr6For "fc00::/64" "powerdns-veth-host";

      ednsCookieSecretIdentifier = noxa.lib.secrets.computeIdentifier {
        module = "powerdns";
        ident = "edns-cookie-secret";
        hosts = [ "lux" ];
      };

      ednsCookieSecret = config.age.secrets.${ednsCookieSecretIdentifier};

      tsigKeySecretIdentifier = noxa.lib.secrets.computeIdentifier {
        module = "powerdns";
        ident = "tsig-key";
        hosts = [ "lux" ];
      };

      tsigKeySecret = config.age.secrets.${tsigKeySecretIdentifier};
      tsigKeyName = "${domain}.${config.mine.info.public.ipv4}";

      secondaries = config.mine.services.powerdns.secondaries;

      mailBackup = config.mine.services.powerdns.mailBackup;

      MX = [
        {
          preference = 10;
          exchange = "mail.${domain}.";
        } # self-hosted, primary
      ]
      ++ optional (mailBackup.mode != "standalone") {
        preference = 20;
        exchange = mailBackup.mx;
      }; # the backup provider, fallback

      # Mail relayed through the backup provider (see the SPF include) is DKIM-signed with
      # its selectors, so point them at the keys it publishes. With an aligned DKIM pass,
      # DMARC passes even when SPF breaks on forwarding.
      backupDkim = optionalAttrs (mailBackup.mode == "backup") (listToAttrs (map
        (selector: nameValuePair "${selector}._domainkey" {
          CNAME = [ "${selector}._domainkey.${mailBackup.dkimSelectorDomain}" ];
        })
        mailBackup.dkimSelectors));

      dkimPublicKey = config.mine.services.powerdns.dkimPublicKey;
      DKIM = optional (dkimPublicKey != null) {
        selector = config.mine.services.powerdns.dkimSelector;
        p = dkimPublicKey;
      };

      # MTA-STS (RFC 8461): senders only deliver over verified TLS to the
      # listed MXs. One policy for every mail domain, they all share MX; the
      # DNS id must change with the policy, so it is derived from it.
      mtaStsPolicy = ''
        version: STSv1
        mode: enforce
        ${concatMapStrings (mx: "mx: ${removeSuffix "." mx.exchange}\n") MX}max_age: 604800
      '';
      mtaStsId = substring 0 20 (builtins.hashString "sha256" mtaStsPolicy);
      # Per mail domain: the policy pointer, the policy host (served by
      # caddy, see below) and where TLS-RPT (RFC 8460) failure reports go.
      mtaStsRecords = {
        _mta-sts.TXT = [ "v=STSv1; id=${mtaStsId}" ];
        mta-sts = {
          A = [ config.mine.info.public.ipv4 ];
          AAAA = [ config.containers.caddy.localAddress6 ];
        };
        "_smtp._tls".TXT = [ "v=TLSRPTv1; rua=mailto:postmaster+tlsrpt@${domain}" ];
      };

      # The subdomains that are mail domains too
      mailDomainRecords = {
          mail = {
            AAAA = [ config.containers.mailserver.localAddress6 ];
            A = [ config.mine.info.public.ipv4 ];
            subdomains.vlan.AAAA = [ config.mine.guestUla.addresses.mailserver ];
          };
          ns1 = {
            A = [ config.mine.info.public.ipv4 ];
            AAAA = [ config.containers.powerdns.localAddress6 ];
          };
          todos = {
            A = [ config.mine.info.public.ipv4 ];
            AAAA = [ config.containers.caddy.localAddress6 ];
          };
          # Vaultwarden on arca (hosts/arca/vaultwarden.nix)
          vault = {
            A = [ self.nixosConfigurations.arca.config.mine.services.vaultwarden.lanAddress ];
            subdomains.vlan.AAAA = [ self.nixosConfigurations.arca.config.mine.services.vaultwarden.vlanAddress ];
          };
          poll = {
            A = [ config.mine.info.public.ipv4 ];
            AAAA = [ config.containers.caddy.localAddress6 ];
          };
          feeds = {
            A = [ config.mine.info.public.ipv4 ];
            AAAA = [ config.containers.caddy.localAddress6 ];
          };
          pki = {
            A = [ config.mine.info.public.ipv4 ];
            AAAA = [ config.containers.caddy.localAddress6 ];
          }; # root cert and CRL of the private CA (hosts/lux/pki.nix), the leaves' CDP/AIA URLs
          captive = {
            A = [ config.mine.info.public.ipv4 ];
            AAAA = [ config.containers.caddy.localAddress6 ];
          }; # connectivity/captive portal check of the laptops (hosts/lux/connectivity_check.nix), plain HTTP
          mx = { }; # mail only: no A/AAAA, gets MX, SPF, DKIM and MTA-STS like every subdomain
        } // genAttrs config.mine.services.powerdns.mailOnlySubdomains (_: { }) // {
          ${removeSuffix ".${domain}" config.mine.services.matrix.domains.turn} = {
            A = [ config.mine.info.public.ipv4 ];
            AAAA = [ config.containers.mtx-co-v6.localAddress6 ];
          };
        } // (
          # matrix./chat./admin./meet.<domain> (turn excluded, see above)
          mapAttrs'
            (_: fqdn: nameValuePair (removeSuffix ".${domain}" fqdn) {
              A = [ config.mine.info.public.ipv4 ];
              AAAA = [ config.containers.caddy.localAddress6 ];
            })
            (removeAttrs config.mine.services.matrix.domains [ "turn" ])
        );

      zoneRecords = with dns.lib.combinators; {
        TTL = 86400; # 24h
        SOA = {
          nameServer = "ns1.${domain}.";
          adminEmail = "security@${domain}";
          # Placeholder, the real serial is filled in at pdns start by
          # pdns-zone-serial (see below).
          serial = 0;
          refresh = 86400; # 24h
          retry = 14400; # 4h
          expire = 604800; # 7 days
          minimum = 3600; # 1h
        };
        A = [ config.mine.info.public.ipv4 ];
        AAAA = [ config.containers.caddy.localAddress6 ];
        TXT = [ "v=spf1 mx${optionalString (mailBackup.mode == "backup") " include:${mailBackup.spfInclude}"} -all" ];
        # Every subdomain is a mail domain too, with the same MX as the apex.
        subdomains = mapAttrs (_: records:
          records // {
            inherit MX DKIM;
            TXT = [ "v=spf1 include:${domain} -all" ];
            subdomains = (records.subdomains or { }) // mtaStsRecords;
          }
        ) mailDomainRecords // {
          autoconfig = {
            A = [ config.mine.info.public.ipv4 ];
            AAAA = [ config.containers.caddy.localAddress6 ];
          };
        }
        # ACME DNS-01 (hosts/lux/acme.nix): the challenge zones delegated to ns1 itself and
        # the _acme-challenge CNAMEs of every certificate name into them
        // config.mine.acme.challengeRecords
        // backupDkim // mtaStsRecords;
        inherit MX DKIM;
        # Receivers reject mail failing both aligned SPF and aligned DKIM.
        # Subdomains without their own _dmarc record fall back to this one.
        DMARC = [
          {
            p = "reject";
            # subdomains without their own _dmarc record (explicit, the default would be p)
            sp = "reject";
            adkim = "strict";
            aspf = "strict";
            rua = "mailto:postmaster+dmarc@${domain}";
          }
        ];
        NS = [ "ns1.${domain}." ] ++ config.mine.services.powerdns.secondaryNameServers;
        # Only Let's Encrypt may issue certificates (Caddy, the mailserver), no wildcards;
        # the subdomains inherit it (CAA is looked up up the tree)
        CAA = [
          { issuerCritical = false; tag = "issue"; value = "letsencrypt.org"; }
          { issuerCritical = false; tag = "issuewild"; value = ";"; }
          { issuerCritical = false; tag = "iodef"; value = "mailto:security@${domain}"; }
        ];
      };

      zoneFile = toString (dns.lib.evalZone domain zoneRecords);
      zoneFilePath = builtins.toFile "${domain}.zone" zoneFile;
    in
    {
      assertions = [
        {
          assertion = mailBackup.mode != "standalone" -> mailBackup.mx != null;
          message = "mine.services.powerdns.mailBackup: mode ${mailBackup.mode} needs mx.";
        }
        {
          assertion = mailBackup.mode == "backup" -> (mailBackup.spfInclude != null && mailBackup.dkimSelectorDomain != null);
          message = "mine.services.powerdns.mailBackup: mode backup needs spfInclude and dkimSelectorDomain.";
        }
      ];

      # DNSSEC: the DS published in .de must match one of the zone's keys, else the zone
      # is bogus for every validating resolver (or, without DS, simply not secured).
      # Fails (systemctl --failed) when it doesn't match or isn't published.
      systemd.services.dnssec-ds-check = {
        description = "Check that the DS record at the registrar matches the zone's DNSSEC keys";
        after = [ "container@powerdns.service" "network-online.target" ];
        wants = [ "network-online.target" ];
        serviceConfig = {
          Type = "oneshot";
          NoNewPrivileges = true;
          ProtectSystem = true;
          ProtectHome = true;
          PrivateTmp = true;
          RestrictRealtime = true;
          RestrictSUIDSGID = true;
          LockPersonality = true;
          RemoveIPC = true;
          UMask = "0077";
        };
        path = [ pkgs.dig pkgs.gnugrep pkgs.gnused pkgs.gawk pkgs.coreutils pkgs.nixos-container ];
        script = ''
          # "<keytag> <algorithm> <digest type> <digest>", digests uppercase without spaces
          norm() { awk '{ d = ""; for (i = 4; i <= NF; i++) d = d $i; print $1, $2, $3, toupper(d) }'; }
          ours="$(nixos-container run powerdns -- pdnsutil export-zone-ds ${domain} \
            | grep -E "IN[[:space:]]+DS" | sed 's/;.*//' | awk '{ $1 = $2 = $3 = ""; print }' | norm | sort -u)"
          published="$(dig +short DS ${domain} | norm | sort -u)"
          if [ -z "$ours" ]; then
            echo "the zone ${domain} is not signed" >&2; exit 1
          fi
          if [ -z "$published" ]; then
            echo "no DS for ${domain} published at the registrar, publish one of:" >&2
            echo "$ours" >&2; exit 1
          fi
          if ! comm -12 <(echo "$ours") <(echo "$published") | grep -q .; then
            echo "the DS published for ${domain} matches none of the zone's keys" >&2
            echo "published: $published" >&2; echo "zone: $ours" >&2; exit 1
          fi
          echo "DS for ${domain} matches the zone's keys"
        '';
      };
      systemd.timers.dnssec-ds-check = {
        wantedBy = [ "timers.target" ];
        timerConfig = {
          OnCalendar = "daily";
          OnBootSec = "15min";
          RandomizedDelaySec = "1h";
        };
      };

      mine.services.geoBlock.exemptPorts.tcp = [ 53 ];
      mine.services.geoBlock.exemptPorts.udp = [ 53 ];

      mine.services.powerdns.mailSubdomains = map (sub: "${sub}.${domain}")
        (attrNames mailDomainRecords);

      containers.caddy.config.services.caddy.virtualHosts = listToAttrs (map
        (mailDomain: nameValuePair "mta-sts.${mailDomain}" {
          extraConfig = ''
            header /.well-known/mta-sts.txt Content-Type "text/plain; charset=utf-8"
            respond /.well-known/mta-sts.txt <<MTA_STS
            ${mtaStsPolicy}MTA_STS 200
            respond 404
          '';
        })
        ([ domain ] ++ config.mine.services.powerdns.mailSubdomains));

      # PowerDNS edns-cookie-secret must be exactly 32 hex chars (16 bytes);
      # agenix-rekey's built-in "hex" generator produces 48 (24 bytes).
      age.generators.hex32 = { pkgs, ... }: "${getExe pkgs.openssl} rand -hex 16";
      # hmac-sha256 TSIG keys are base64-encoded 32-byte secrets (pdnsutil's own
      # expected format), not the hex the hex32 generator above produces.
      age.generators.base64_32 = { pkgs, ... }: "${getExe pkgs.openssl} rand -base64 32";

      noxa.secrets.def = [
        {
          ident = "edns-cookie-secret";
          module = "powerdns";
          hosts = [ "lux" ];
          generator.script = "hex32";
        }
        {
          ident = "tsig-key";
          module = "powerdns";
          hosts = [ "lux" ];
          generator.script = "base64_32";
        }
      ];

      # systemd-nspawn's --bind(-ro)= parses its argument as a colon-separated
      # tuple, remove the colons
      age.secrets.${ednsCookieSecretIdentifier}.name = "powerdns-edns-cookie-secret";
      age.secrets.${tsigKeySecretIdentifier}.name = "powerdns-tsig-key";

      containers.powerdns = {
        autoStart = true;
        privateNetwork = true;
        inherit hostAddress6;
        localAddress6 = luxAddr6For luxPublicNetwork6 "powerdns";
        ephemeral = true;
        inherit specialArgs;

        bindMounts.data = {
          hostPath = "/persist/data/powerdns";
          mountPoint = "/var/lib/powerdns";
          isReadOnly = false;
        };
        bindMounts.ednsCookieSecret = {
          hostPath = ednsCookieSecret.path;
          mountPoint = "/run/secrets/powerdns-edns-cookie-secret";
          isReadOnly = true;
        };
        bindMounts.tsigKeySecret = {
          hostPath = tsigKeySecret.path;
          mountPoint = "/run/secrets/powerdns-tsig-key";
          isReadOnly = true;
        };

        config = { pkgs, ... }: {
          imports = [ (import ./container-common.nix { inherit (config.system) stateVersion; inherit (config.time) timeZone; inherit hostAddress6; }) ];

          networking.firewall.allowedTCPPorts = [ 53 ];
          networking.firewall.allowedUDPPorts = [ 53 ];

          environment.systemPackages = [ pkgs.pdns ];

          # The ACME zones as `native`: no NOTIFY/AXFR to the secondaries, only ns1
          # serves them (the delegations name ns1 alone).
          environment.etc."powerdns/named.conf".text = ''
            zone "${domain}" {
              type master;
              file "/run/pdns/zones/${domain}.zone";
            };
          '' + concatMapStrings
            (z: ''
              zone "${z.zone}" {
                type native;
                file "${z.hostPath}/zone";
              };
            '')
            (attrValues config.mine.acme.zones);

          services.powerdns = {
            enable = true;
            extraConfig = ''
              launch=bind
              bind-config=/etc/powerdns/named.conf
              bind-dnssec-db=/var/lib/powerdns/dnssec.sqlite3
              # reload changed zone files (the ACME challenge zones, hosts/lux/acme.nix)
              bind-check-interval=2

              # IPv6-only
              local-address=::

              # Avoid disclosing the exact PowerDNS version to CH TXT version.bind queries
              version-string=anonymous

              include-dir=/run/pdns/secrets

              primary=yes
              allow-axfr-ips=${concatStringsSep "," secondaries}
              also-notify=${concatStringsSep "," secondaries}
            '';
          };

          systemd.services.pdns.serviceConfig.ExecStartPre = [
            "+${pkgs.writeShellScript "pdns-zone-serial" ''
              set -eu
              state=/var/lib/powerdns/zone-serial-${domain}
              hash=$(${getExe' pkgs.coreutils "sha256sum"} ${zoneFilePath} | ${getExe' pkgs.coreutils "cut"} -d' ' -f1)
              oldHash= oldSerial=0
              [ -f "$state" ] && read -r oldHash oldSerial < "$state"
              serial=$oldSerial
              if [ "$hash" != "$oldHash" ]; then
                serial=$(( oldSerial + 1 ))
                echo "$hash $serial" > "$state.tmp"
                mv "$state.tmp" "$state"
              fi
              mkdir -p /run/pdns/zones
              ${getExe pkgs.gnused} -E \
                's/^(${escapeRegex domain}\. IN SOA [^(]*\()0 /\1'"$serial"' /' \
                ${zoneFilePath} > /run/pdns/zones/${domain}.zone
              ${getExe pkgs.gnugrep} -q "(''${serial} " /run/pdns/zones/${domain}.zone
              chmod 0644 /run/pdns/zones/${domain}.zone
            ''}"
            "+${pkgs.writeShellScript "pdns-init-dnssec-db" ''
              mkdir -p /run/pdns/secrets
              # SQLite needs write access to the *directory* (to create
              # journal/WAL files), not just the db file itself, or pdns_server
              # (running as user pdns) fails with "attempt to write a
              # readonly database" even though the file is chowned below.
              chown pdns:pdns /var/lib/powerdns
              db=/var/lib/powerdns/dnssec.sqlite3
              if [ ! -f "$db" ]; then
                ${getExe' pkgs.pdns "pdnsutil"} create-bind-db "$db"
                chown pdns:pdns "$db"
              fi
            ''}"
            "+${pkgs.writeShellScript "pdns-edns-cookie-conf" ''
              mkdir -p /run/pdns/secrets
              echo "edns-cookie-secret=$(cat /run/secrets/powerdns-edns-cookie-secret)" > /run/pdns/secrets/edns-cookie-secret.conf
              chown pdns:pdns /run/pdns/secrets/edns-cookie-secret.conf
              chmod 600 /run/pdns/secrets/edns-cookie-secret.conf
            ''}"
            "+${pkgs.writeShellScript "pdns-tsig-key-import" ''
              ${getExe' pkgs.pdns "pdnsutil"} tsigkey import ${tsigKeyName} hmac-sha256 "$(cat /run/secrets/powerdns-tsig-key)"
              ${getExe' pkgs.pdns "pdnsutil"} metadata set ${domain} TSIG-ALLOW-AXFR ${tsigKeyName}
            ''}"
            # DNSSEC: the zone is signed from the first start on (keys in the persisted
            # dnssec.sqlite3). The DS record has to be published at the registrar (DENIC)
            # once by hand: `pdnsutil export-zone-ds <domain>` in this container;
            # dnssec-ds-check on lux reports whether it matches.
            "+${pkgs.writeShellScript "pdns-secure-zone" ''
              if ${getExe' pkgs.pdns "pdnsutil"} show-zone ${domain} 2>&1 | ${getExe pkgs.gnugrep} -q "Zone is not actively secured"; then
                ${getExe' pkgs.pdns "pdnsutil"} secure-zone ${domain}
              fi
            ''}"
          ];

          # NOTIFY on restart
          systemd.services.pdns.serviceConfig.ExecStartPost = [
            "+${pkgs.writeShellScript "pdns-notify-secondaries" ''
              ${getExe' pkgs.pdns "pdns_control"} --socket-dir=/run/pdns notify ${domain} \
                || echo "could not queue the NOTIFY for ${domain}" >&2
            ''}"
          ];
        };
      };
    };
}
