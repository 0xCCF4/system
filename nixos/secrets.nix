{ noxa
, lib
, config
, ...
}:
with lib;
{

  config = {
    noxa.sshHostKeys.generate = true;

    # master identity: `age-keygen -pq`, passphrase-protected
    noxa.secrets.options.masterIdentities = [
      {
        identity = "/home/mx/Documents/nixos-new/external/private/secrets/master.age";
        pubkey = removeSuffix "\n" (builtins.readFile ../external/private/secrets/master.pub);
      }
    ];

    noxa.secrets.secretsPath = mkIf (config.noxa.secrets.enable) (
      let
        path = ./../external/private/secrets;
      in
      if pathExists path then
        path
      else
        with noxa.lib.ansi;
        throw "${fgRed}The secrets path ${
          fgCyan + toString path + fgRed
        } was not found. Did you run with ${fgCyan}?submodules=1${fgRed}, or did you just cloned this repo? ${fgYellow}Suggestion: Change ${fgCyan}noxa.secrets.secretsPath${fgYellow} to another path.${reset}"
    );
  };
}
