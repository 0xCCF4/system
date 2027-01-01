{ lib
, self
, config
, pkgs
, noxa
, ...
}:
with lib;
# Vaultwarden, private: reachable as https://vault.<domain> from arca's LAN and that LAN's
# VPN (the public name resolves to arca's LAN address, external/private), and from the
# fleet over cloud-admin (their resolvers answer arca's ULA there, see `dns.extraNames`).
# WireGuard peers without these resolvers (phones) use vlan.vault.<domain> (`vlanDomain`).
#
#   client --LAN IPv4 / cloud-admin ULA--> caddy on the host (TLS, ACME DNS-01) --ULA--> microVM `vault` (vaultwarden)
#
# The microVMs are IPv6 only on the fleet ULA (nixos/microvm/networking.nix), the clients
# IPv4: caddy terminates TLS on the host and proxies to the VM's ULA. The VM has no internet,
# its only connection out is the submission to lux's mailserver over cloud-admin.
let
  cfg = config.mine.services.vaultwarden;
  domain = self.lib.requireOption "mine.info.domain" config.mine.info.domain;
  ula = config.mine.guestUla;
  lux = self.nixosConfigurations.lux.config;

  vmName = "vault";
  vmAddress = ula.addresses.${vmName};
  port = 8222;
  uid = 2010;
  dataDir = "/persist/microvms/${vmName}/vaultwarden";

  # lux's mailserver on its ULA, the submission name the cloud-admin peers use (its
  # certificate covers it, hosts/lux/mailserver.nix)
  mailHost = "vlan.mail.${domain}";
  mailAddress = lux.mine.guestUla.addresses.mailserver;
  # arca's challenge zone on lux (hosts/lux/acme.nix)
  luxAcme = lux.mine.acme.remotes.arca;

  secret = ident: config.age.secrets.${noxa.lib.secrets.computeIdentifier ident}.path;
  adminPassword = { module = "vaultwarden"; ident = "admin-password"; hosts = [ "arca" ]; };
  adminToken = { module = "vaultwarden"; ident = "admin-token"; hosts = [ "arca" ]; };
  # the password of info@vault.<domain> on lux's mailserver, shared with lux
  smtpPassword = { module = "mailserver"; ident = "vaultwarden-password"; hosts = [ "arca" "lux" ]; };
  # the VM's systemd credentials: name -> agenix path on the host
  credentials = {
    vaultwarden-admin-token = secret adminToken;
    vaultwarden-smtp-password = secret smtpPassword;
  };
in
{
  options.mine.services.vaultwarden = with types; {
    domain = mkOption {
      type = str;
      default = "vault.${domain}";
      description = "The name Vaultwarden is served on (the clients' server URL).";
    };
    vlanDomain = mkOption {
      type = str;
      default = "vlan.${cfg.domain}";
      defaultText = literalExpression ''"vlan.''${domain}"'';
      description = ''
        Second name of the same server, publicly resolving to arca's cloud-admin ULA
        (hosts/lux/powerdns.nix): for WireGuard peers without the fleet's resolver (phones).
      '';
    };
    vlanAddress = mkOption {
      type = str;
      readOnly = true;
      default = (noxa.lib.net.decompose (findFirst noxa.lib.net.ip6.check
        (throw "arca has no IPv6 address in cloud-admin")
        config.noxa.wireguard.interfaces.cloud-admin.deviceAddresses)).addressNoMask;
      defaultText = literalExpression "arca's IPv6 address in cloud-admin";
      description = "The AAAA record of `vlanDomain`.";
    };
    lanAddress = mkOption {
      type = str;
      description = "arca's static IPv4 on its LAN, the A record of `domain` (hosts/lux/powerdns.nix). Set in external/private.";
    };
    fail2banIgnore = mkOption {
      type = listOf str;
      default = [ ];
      description = ''
        Addresses the Vaultwarden jail never bans, besides loopback: e.g. the LAN's router, when
        VPN clients behind it reach arca NATed to its address. Set in external/private.
      '';
    };
  };

  config = {
    noxa.secrets.def = [
      (adminPassword // { generator.script = "alnum"; })
      (adminToken // {
        generator = {
          dependencies = [ config.age.secrets.${noxa.lib.secrets.computeIdentifier adminPassword} ];
          # Vaultwarden's recommended parameters (its wiki, "Enabling admin page")
          script = { pkgs, lib, deps, decrypt, ... }: ''
            ${decrypt} ${lib.escapeShellArg (lib.head deps).file} | tr -d '\n' \
              | ${pkgs.libargon2}/bin/argon2 "$(${pkgs.openssl}/bin/openssl rand -base64 32)" -e -id -k 65540 -t 3 -p 4
          '';
        };
      })
      (smtpPassword // { generator.script = "alnum"; })
    ];
    # only the hash goes to arca; the password stays encrypted to the master key (agenix
    # decrypts it for you: the login of /admin)
    age.secrets.${noxa.lib.secrets.computeIdentifier adminPassword}.intermediary = true;

    mine.microvm.names = [ vmName ];
    microvm.vms.${vmName} = {
      restartIfChanged = true;
      config = { pkgs, ... }: {
        imports = [ ../../hardware/microvm.nix ];
        microvm.mem = 768;
        microvm.vcpu = 1;

        microvm.shares = [{
          proto = "virtiofs";
          tag = "vaultwarden";
          source = dataDir;
          mountPoint = "/var/lib/vaultwarden";
        }];

        # systemd credentials (qemu fw_cfg), read at the VM's start: no secret on a share.
        # Not the agenix paths themselves: qemu splits its -fw_cfg options at commas (the
        # names contain some) and runs as microvm, the secrets are root's. microvm@vault
        # loads them below, qemu (its ExecStart) reads its own credentials directory.
        microvm.credentialFiles = genAttrs (attrNames credentials)
          (name: "/run/credentials/microvm@${vmName}.service/${name}");

        users.users.vaultwarden = {
          uid = mkForce uid;
          isSystemUser = true;
        };
        users.groups.vaultwarden.gid = mkForce uid;

        # no resolver needed: the only name it connects to
        networking.hosts.${mailAddress} = [ mailHost ];

        services.vaultwarden = {
          enable = true;
          config = {
            DOMAIN = "https://${cfg.domain}";
            SIGNUPS_ALLOWED = false;
            ROCKET_ADDRESS = "::";
            ROCKET_PORT = port;
            ENABLE_WEBSOCKET = true;

            # caddy on the host sets X-Forwarded-For, connecting from the host's address on
            # the tap (the next hop of the VM). Only that peer is trusted.
            IP_HEADER = "X-Forwarded-For";
            IP_HEADER_TRUSTED_PROXIES = ula.hostAddress;

            # no internet in the VM
            DISABLE_ICON_DOWNLOAD = true;

            SMTP_HOST = mailHost;
            SMTP_PORT = 465;
            SMTP_SECURITY = "force_tls";
            SMTP_FROM = "info@${cfg.domain}";
            SMTP_FROM_NAME = "Vaultwarden";
            SMTP_USERNAME = "info@${cfg.domain}";
          };
        };
        # Vaultwarden reads <NAME>_FILE for every setting; %d is the credentials directory
        systemd.services.vaultwarden = {
          serviceConfig.LoadCredential = [
            "admin-token:vaultwarden-admin-token"
            "smtp-password:vaultwarden-smtp-password"
          ];
          environment = {
            ADMIN_TOKEN_FILE = "%d/admin-token";
            SMTP_PASSWORD_FILE = "%d/smtp-password";
          };
        };

        networking.firewall.allowedTCPPorts = [ port ];

        # The clock after the host's nightly suspend (power.nix): straight from the host's
        # clock (KVM PTP), no network needed, stepped at any offset
        boot.kernelModules = [ "ptp_kvm" ];
        services.timesyncd.enable = false;
        services.chrony = {
          enable = true;
          servers = [ ];
          extraConfig = ''
            refclock PHC /dev/ptp0 poll 2
            makestep 1 -1
          '';
        };
      };
    };

    # systemd (as root) copies the root-only secrets into the unit's credentials directory,
    # readable by its user microvm (microvm.credentialFiles above)
    systemd.services."microvm@${vmName}" = {
      serviceConfig.LoadCredential = mapAttrsToList (name: path: "${name}:${path}") credentials;
      restartTriggers = map (ident: baseNameOf (toString config.age.secrets.${noxa.lib.secrets.computeIdentifier ident}.file))
        [ adminToken smtpPassword ];
    };

    systemd.tmpfiles.rules = [
      "d /persist/microvms/${vmName} 0755 root root -"
      "d ${dataDir} 0700 ${toString uid} ${toString uid} -"
    ];

    # IPv6 only (ULA), own tap. <ula>: towards lux's mailserver over cloud-admin, limited
    # to that by the forward chain in firewall.nix; <host>: caddy on the host reaches it.
    mine.vm.guests.${vmName}.dns = false;
    mine.vm.networks.${vmName}.members = [ vmName "<ula>" "<host>" ];

    noxa.wireguard.interfaces.cloud-admin.dns.extraNames = [ cfg.domain cfg.vlanDomain ];

    # --- TLS and the proxy on the host ----------------------------------------------------
    services.caddy = {
      enable = true;
      globalConfig = ''
        auto_https disable_certs
      '';
      virtualHosts.${cfg.domain} = {
        serverAliases = [ cfg.vlanDomain ];
        useACMEHost = cfg.domain;
        # Bitwarden clients send tokens in the query (the websocket's access_token, the
        # attachment downloads' token): not into the access log (as on lux, hosts/lux/caddy.nix)
        logFormat = ''
          output file ${config.services.caddy.logDir}/access-${cfg.domain}.log
          format filter {
            request>uri query {
              replace access_token REDACTED
              replace token REDACTED
            }
          }
        '';
        extraConfig = ''
          tls {
            protocols tls1.3 tls1.3
            client_auth {
              mode require_and_verify
              trust_pool file ${concatMapStringsSep " " (file: "${file}") config.mine.services.caddyProxy.clientCaFiles}
            }
          }
          reverse_proxy [${vmAddress}]:${toString port}
        '';
      };
    };

    # Brute force (passwords, TOTP, admin token): Vaultwarden logs the client's address
    # (X-Forwarded-For from caddy), fail2ban reads the VM's journal on the host
    # (nixos/microvm/journal.nix) and bans in front of caddy.
    services.fail2ban.enable = true;
    services.fail2ban.jails.vaultwarden.settings = {
      enabled = true;
      # fail2ban's bundled filter.d/vaultwarden.conf
      filter = "vaultwarden";
      backend = ''systemd[journalpath="/var/log/microvm/${vmName}/journal"]'';
      journalmatch = "_SYSTEMD_UNIT=vaultwarden.service";
      port = "80,443";
      findtime = "10m";
      maxretry = 5;
      bantime = "1h";
      # the clients are in private ranges, which nixos/fail2ban.nix ignores: here only
      # loopback and fail2banIgnore are spared
      ignoreip = concatStringsSep " " ([ "127.0.0.1/8" "::1" ] ++ cfg.fail2banIgnore);
    };

    # --- ACME DNS-01 through lux ----------------------------------------------------------
    # lux delegates arca._acme.<domain> to its ns1 (mine.acme.remotes.arca in
    # hosts/lux/acme.nix); lego's exec provider writes the TXT records there over SSH, with
    # a noxa grant: the key may only run `present` or `cleanup`, the zone script on lux checks
    # the rest.
    ssh.grants.acme-lux = {
      from = "acme";
      to = {
        node = "lux";
        user = luxAcme.user;
        hostname = "lux.vlan";
        extraOptions = {
          BatchMode = "yes";
          StrictHostKeyChecking = "yes";
          ConnectTimeout = "15";
        };
      };
      # only from arca's cloud-admin ULA (lux's sshd takes nothing else there anyway)
      options.extraOptions = [
        ''from="${concatMapStringsSep "," (a: (noxa.lib.net.decompose a).addressNoMask)
          (filter noxa.lib.net.ip6.check config.noxa.wireguard.interfaces.cloud-admin.deviceAddresses)}"''
      ];
      # `ssh acme-lux present|cleanup <fqdn> <value>`: the mode picks the command, the two
      # other words are passed on
      commands = { writeShellApplication, ... }: map
        (mode: {
          command = writeShellApplication {
            name = "acme-zone-${mode}";
            text = ''exec ${getExe luxAcme.script} ${mode} "$@"'';
          };
          aliases = [ mode ];
          passParameters = true;
        })
        [ "present" "cleanup" ];
      showAvailableCommands = false;
    };
    # the grant's SSH config (home-manager) for the system user acme
    mine.fakeUsers = [ "acme" ];

    security.acme = {
      acceptTerms = true;
      defaults.email = "security@${domain}";
      certs.${cfg.domain} = {
        extraDomainNames = [ cfg.vlanDomain ];
        keyType = "ec384";
        group = config.services.caddy.group;
        reloadServices = [ "caddy.service" ];
        dnsProvider = "exec";
        # ns1 (lux) itself for the propagation checks, not a cache
        dnsResolver = "${lux.mine.info.public.ipv4}:53";
        environmentFile =
          let
            push = pkgs.writeShellApplication {
              name = "acme-zone-push";
              runtimeInputs = [ pkgs.openssh ];
              # lego: `<script> present|cleanup <fqdn> <value>`, the remote end checks all of it
              # the grant's alias (~acme/.ssh/config: key, user, lux's pinned host key)
              text = ''
                exec ssh acme-lux "$@"
              '';
            };
          in
          pkgs.writeText "acme-exec-arca.env" ''
            EXEC_PATH=${getExe push}
            EXEC_POLLING_INTERVAL=2
            EXEC_SEQUENCE_INTERVAL=5
            EXEC_PROPAGATION_TIMEOUT=180
          '';
      };
    };
    # the orders need cloud-admin (lux.vlan)
    systemd.services."acme-order-renew-${cfg.domain}" = {
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
    };
  };
}
