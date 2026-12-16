{ config
, lib
, options
, utils
, pkgs
, noxa
, self
, ...
}:
with lib;
with builtins;
{
  options.mine.boot.remoteUnlock =
    with types;
    mkOption {
      type = bool;
      default = false;
      description = ''
        Enable SSH access to the initrd for remote unlocking of LUKS volumes.
      '';
    };

  options.mine.boot.remoteUnlockTorOnly =
    with types;
    mkOption {
      type = bool;
      default = true;
      description = ''
        Only reach the initrd's SSH through the Tor hidden service (`mine.boot.tor`): sshd
        listens on loopback, where Tor delivers the connections, not on the network. The
        initrd has no firewall, otherwise its SSH is open to every network the host is on.
      '';
    };

  options.mine.boot.remoteUnlockClient =
    with types;
    mkOption {
      type = bool;
      default = false;
      description = ''
        Unlock the other hosts from this machine: runs a Tor client (SOCKS on 127.0.0.1:9050)
        and gives the admins `ssh unlock-<host>` for every node with `mine.boot.remoteUnlock`,
        through its onion service, pinned to its initrd host key. No trust on first use, no
        manual known_hosts entries.
      '';
    };

  config =
    let
      cfg = config.mine.boot.remoteUnlock;
      admins = filterAttrs (name: _: elem name config.mine.admins) config.users.users;
      # the initrd SSH host key
      sshdKey = { ident = "sshd-mldsa44"; generator = "ssh-keys-mldsa44-ed25519"; };

      startsWith = prefix: str: substring 0 (stringLength prefix) str == prefix;

      removeRestrictionsFromKey =
        key:
        concatStringsSep " " (
          let
            splitted = (splitString " " key);
          in
          if startsWith "ssh" (head splitted) then splitted else tail splitted
        );
      # --- client: `ssh unlock-<host>` to the initrd of the other hosts, via Tor ---------------
      bootSecretFile = node: ident: node.config.age.secrets.${
        noxa.lib.secrets.computeIdentifier { inherit ident; module = "mine.boot"; }
      }.rekeyFile;
      fileLine = file: removeSuffix "\n" (readFile file);

      unlockTargets = filterAttrs
        (name: node: name != config.networking.hostName
          && (node.config.mine.boot.remoteUnlock or false)
          && node.config.mine.boot.tor.enable)
        self.nixosConfigurations;

      unlockEntry = name: node:
        let
          ncfg = node.config;
          onion = fileLine (noxa.lib.filesystem.withExtension (bootSecretFile node "onion-service") "name");
          # the initrd host key (see sshdKey), without the comment
          hostKey = concatStringsSep " " (take 2 (splitString " " (fileLine
            (noxa.lib.filesystem.withExtension
              (bootSecretFile node sshdKey.ident) "pub"))));
          # onion port = initrd SSH port: this module publishes `port = <ssh port>` (see below)
          port = ncfg.boot.initrd.network.ssh.port;
          knownHost = if port == 22 then onion else "[${onion}]:${toString port}";
        in
        nameValuePair "unlock-${name}" ({
          HostName = onion;
          Port = port;
          User = "root"; # shell: systemd-tty-ask-password-agent
          RequestTTY = "yes";
          ProxyCommand = "${getExe' pkgs.netcat-openbsd "nc"} -X 5 -x 127.0.0.1:9050 %h %p";
          UserKnownHostsFile = toString (pkgs.writeText "known-hosts-unlock-${name}" "${knownHost} ${hostKey}\n");
          GlobalKnownHostsFile = "/dev/null";
          StrictHostKeyChecking = "yes";
          CheckHostIP = "no";
          # only the pinned key type, no fallback to another host key
          HostKeyAlgorithms = head (splitString " " hostKey);
        } // optionalAttrs (config.age.secrets ? "host:noxa-ssh::ssh-key-${name}") {
          # the ML-DSA key of this host's admin grant (nixos/ssh.nix): the initrd accepts the
          # admins' authorized keys, which are the grant keys (no static login key anymore)
          IdentityFile = config.age.secrets."host:noxa-ssh::ssh-key-${name}".path;
          IdentitiesOnly = true;
        } // optionalAttrs config.ssh.postQuantum.enable {
          KexAlgorithms = concatStringsSep "," config.ssh.postQuantum.kexAlgorithms;
        });
    in
    mkMerge [
    (mkIf cfg {
      assertions = [{
        assertion = config.mine.boot.remoteUnlockTorOnly ->
          (config.mine.boot.tor.enable && any
            (p: p.bind == "127.0.0.1" && p.bindPort == config.boot.initrd.network.ssh.port)
            config.mine.boot.tor.ports);
        message = "mine.boot.remoteUnlockTorOnly: the initrd's SSH would be unreachable, it needs a mine.boot.tor port to 127.0.0.1:${toString config.boot.initrd.network.ssh.port}.";
      }];
    })

    (mkIf config.mine.boot.remoteUnlockClient {
      # SOCKS proxy on 127.0.0.1:9050 for the onion connections (client only, no relay)
      services.tor = {
        enable = mkDefault true;
        client.enable = mkDefault true;
      };

      systemd.services.tor = {
        wants = [ "network-online.target" ];
        after = [ "network-online.target" ];
      };

      home-manager.users = genAttrs config.mine.admins (_: {
        programs.ssh.settings = mapAttrs' unlockEntry unlockTargets;
      });
    })

    (mkIf cfg {

      mine.boot.tor.ports = [
        {
          port = config.boot.initrd.network.ssh.port;
        }
      ];

      noxa.secrets.def = [
        {
          ident = sshdKey.ident;
          module = "mine.boot";
          generator.script = sshdKey.generator;
        }
      ];

      boot.initrd = {
        network = {
          enable = true;
          ssh = mkIf (!config.age.rekey.initialRollout) {
            enable = true;
            port = mkDefault 22;
            # only the admins: the initrd's sshd drops the keys' options (a root shell for
            # the unlock), a service user's key (e.g. zrb, restricted to its command) would
            # become a full login with port forwarding
            authorizedKeys = flatten (
              mapAttrsToList
                (
                  username: user: map removeRestrictionsFromKey user.openssh.authorizedKeys.keys
                )
                admins
            );
            authorizedKeyFiles = flatten (
              mapAttrsToList (username: user: user.openssh.authorizedKeys.keyFiles) admins
            );
            hostKeys = [ "/etc/ssh/host_key" ];
            extraConfig = ''
              PasswordAuthentication no
            '' + optionalString config.mine.boot.remoteUnlockTorOnly ''
              ListenAddress 127.0.0.1:${toString config.boot.initrd.network.ssh.port}
            '';
          };
        };

        secrets = mkIf (!config.age.rekey.initialRollout) {
          "/etc/ssh/host_key" =
            mkForce
              config.age.secrets.${
              noxa.lib.secrets.computeIdentifier {
                ident = sshdKey.ident;
                module = "mine.boot";
              }
              }.path;
        };

        systemd.users.root.shell = "/bin/systemd-tty-ask-password-agent";

        #systemd.storePaths = [
        #    "${pkgs.busybox}/bin/cp"
        #    "${pkgs.busybox}/bin/chmod"
        #  ];
        #
        #systemd.services.create-shell = {
        #  requiredBy = [ "sshd.service" ];
        #  before = [ "sshd.service" ];
        #  after = [
        #    "initrd-nixos-copy-secrets.service"
        #  ];
        #
        #  unitConfig.DefaultDependencies = false;
        #
        #  enableStrictShellChecks = true;
        #  serviceConfig = {
        #    Type = "oneshot";
        #  };
        #  script = ''
        #    ${pkgs.busybox}/bin/cp ${config.boot.initrd.systemd.package}/bin/systemd-tty-ask-password-agent /bin/systemd-tty-ask-password-agent-suid
        #    ${pkgs.busybox}/bin/chmod u+s /bin/systemd-tty-ask-password-agent-suid
        #  '';
        #};

        #systemd.users = mkMerge (mapAttrsToList
        #  (name: userCfg: mkIf (userCfg.isNormalUser && userCfg.enable) {
        #    "${name}" = {
        #      inherit (userCfg) uid;
        #      group = "nogroup";
        #      shell = "/bin/systemd-tty-ask-password-agent";
        #    };
        #  })
        #  config.users.users);

        #systemd.contents = mkMerge (mapAttrsToList
        #  (name: userCfg: mkIf (userCfg.isNormalUser && userCfg.enable) {
        #    "/etc/ssh/authorized_keys.d/${name}".text = concatStringsSep "\n" (
        #      config.boot.initrd.network.ssh.authorizedKeys
        #      ++ (map (file: lib.fileContents file) config.boot.initrd.network.ssh.authorizedKeyFiles)
        #      ++ config.users.users.${name}.openssh.authorizedKeys.keys
        #      ++ (map (file: lib.fileContents file) config.users.users.${name}.openssh.authorizedKeys.keyFiles)
        #    );
        #  })
        #  config.users.users);
      };
    })
    ];
}
