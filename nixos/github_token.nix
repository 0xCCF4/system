{ config
, lib
, noxa
, ...
}:
with lib;
let
  cfg = config.mine.githubToken;

  secretModule = "github";
  secretIdent = "api-token";
  identifier = noxa.lib.secrets.computeIdentifier {
    module = secretModule;
    ident = secretIdent;
  };
in
{
  options.mine.githubToken = with types; {
    enable = mkOption {
      type = bool;
      default = true;
      description = ''
        Authenticate Nix's GitHub requests with a personal access token.
      '';
    };
  };

  config = mkIf (cfg.enable && config.noxa.secrets.enable) {
    noxa.secrets.def = [
      {
        ident = secretIdent;
        module = secretModule;
        global = true;
        owner = "mx";
        mode = "0400";
      }
    ];

    age.secrets.${identifier}.name = "github-api-token";

    nix.extraOptions = "!include ${config.age.secrets.${identifier}.path}";
  };
}
