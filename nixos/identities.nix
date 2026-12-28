{ config, lib, pkgs, ... }:
with lib;
# The host's keys: an ML-KEM age identity for the secrets, an ML-DSA SSH host key, and SSH
# with ML-KEM key exchange and ML-DSA keys only.
let
  cfg = config.mine.identities;
  persist = config.mine.persistence;

  kexAlgorithms = [
    "mlkem768x25519-sha256"
    "sntrup761x25519-sha512"
    "sntrup761x25519-sha512@openssh.com"
  ];
  keyType = "mldsa44-ed25519";
  keyAlgorithm = "ssh-${keyType}";

  fileLine = file: removeSuffix "\n" (builtins.readFile file);

  # authorized keys (with their `option,...` prefix) of another type: they couldn't log in
  otherAuthorizedKeys = flatten (mapAttrsToList
    (name: user: map (key: "${name}: ${key}")
      (filter (key: !(hasInfix "${keyAlgorithm} " key)) user.openssh.authorizedKeys.keys))
    config.users.users);
in
{
  options.mine.identities = with types; {
    ageKey = mkOption {
      type = str;
      default =
        if persist.enable
        then "${persist.rootDirectory}/system/etc/age/host-pq.key"
        else "/etc/age/host-pq.key";
      defaultText = literalExpression ''"<persistent root>/system/etc/age/host-pq.key"'';
      description = ''
        The host's age identity for the secrets (`age-keygen -pq`, ML-KEM-768 + X25519), created
        on activation if missing, its public key next to it (`<key>.pub`). On persistence hosts
        it lives on the persistent filesystem directly: agenix decrypts in the activation
        script, before impermanence's bind mounts exist.
      '';
    };

    secretsPubkeyFile = mkOption {
      type = path;
      default = ../external/private/secrets/identities + "/${config.networking.hostName}.secrets.pub";
      defaultText = literalExpression ''../external/private/secrets/identities + "/<hostName>.secrets.pub"'';
      description = ''
        Public key of `ageKey`, collected from the host (`scripts/collect-identities.sh`): the
        recipient of the host's secrets. Missing (a new host), the host is in agenix's initial
        rollout and gets no secrets until the key is collected and the secrets are rekeyed.
      '';
    };

    sshPubkeyFile = mkOption {
      type = path;
      default = ../external/private/secrets/identities + "/${config.networking.hostName}.ssh.pub";
      defaultText = literalExpression ''../external/private/secrets/identities + "/<hostName>.ssh.pub"'';
      description = ''
        The host's SSH host key (`${keyAlgorithm} <base64>`), collected with
        `scripts/collect-identities.sh`. The SSH grants to this host pin it.
      '';
    };
  };

  config = {
    assertions = [{
      assertion = otherAuthorizedKeys == [ ];
      message = "SSH accepts only ${keyAlgorithm} keys, these authorized keys would not work:\n  ${concatStringsSep "\n  " (map (k: substring 0 120 k) otherAuthorizedKeys)}";
    }];

    warnings = optional (!builtins.pathExists cfg.secretsPubkeyFile)
      "${config.networking.hostName}: no age public key (${toString cfg.secretsPubkeyFile}), the host gets no secrets. Deploy it, then run scripts/collect-identities.sh and rekey.";

    # --- age ---------------------------------------------------------------------------------
    system.activationScripts.ageHostKey = {
      deps = [ "specialfs" ];
      text = ''
        if ! [ -s ${escapeShellArg cfg.ageKey} ]; then
          echo '[identities] generating the age host identity'
          install -d -m 0755 -o 0 -g 0 "$(dirname ${escapeShellArg cfg.ageKey})"
          (umask 0377 && ${getExe' pkgs.age "age-keygen"} -pq -o ${escapeShellArg "${cfg.ageKey}.tmp"} 2>/dev/null) \
            && mv ${escapeShellArg "${cfg.ageKey}.tmp"} ${escapeShellArg cfg.ageKey}
        fi
        ${getExe' pkgs.age "age-keygen"} -y ${escapeShellArg cfg.ageKey} \
          | install -m 0444 /dev/stdin ${escapeShellArg "${cfg.ageKey}.pub"}
      '';
    };
    system.activationScripts.agenixInstall.deps = [ "ageHostKey" ];

    noxa.secrets.options.hostPubkey = mkIf (builtins.pathExists cfg.secretsPubkeyFile)
      (fileLine cfg.secretsPubkeyFile);
    noxa.sshHostKeys.publicKey = mkIf (builtins.pathExists cfg.sshPubkeyFile)
      (fileLine cfg.sshPubkeyFile);

    # rage (agenix' default) can't read `age-keygen -pq` identities, age >= 1.3 can
    age.ageBin = getExe pkgs.age;
    age.identityPaths = mkForce [ cfg.ageKey ];

    # --- SSH ---------------------------------------------------------------------------------
    services.openssh.hostKeys = mkForce [{ type = keyType; path = "/etc/ssh/ssh_host_mldsa44_ed25519_key"; }];
    services.openssh.settings = {
      KexAlgorithms = kexAlgorithms;
      HostKeyAlgorithms = keyAlgorithm;
      PubkeyAcceptedAlgorithms = keyAlgorithm;
    };
    boot.initrd.network.ssh.extraConfig = ''
      KexAlgorithms ${concatStringsSep "," kexAlgorithms}
      PubkeyAcceptedAlgorithms ${keyAlgorithm}
    '';

    # client side towards the own nodes and the grants (noxa `ssh.postQuantum`); mkOptionDefault:
    # added to noxa's default patterns (the node names), not replacing them
    ssh.postQuantum.hostPatterns = mkOptionDefault [ "*.vlan" ];
    ssh.postQuantum.mldsaHostKeysOnly = true;
  };
}
