{ config
, pkgs
, lib
, mineSelf
, osConfig
, ...
}:
with lib;
let
  # This user's client certificate on this host (nixos/tls.nix), null when it
  # has none. `or` also covers a missing osConfig.
  hostCert = osConfig.mine.tls.clientCert.files.${config.home.username} or null;
in
{
  options.home.mine.vota = with types; {
    enable = mkOption {
      type = bool;
      default = mineSelf.lib.evalMissingOption osConfig.mine.presets "isWorkstation" false;
      description = "Install the `vota ballot …` client for Vota's admin API.";
    };

    package = mkOption {
      type = pkgs.lib.types.package;
      default = pkgs.vota;
      description = "The Vota package to use.";
    };

    url = mkOption {
      type = nullOr str;
      default = null;
      description = ''
        Default server URL, used when neither `--url` nor VOTA_URL is given.
      '';
      example = "https://vote.example.org/";
    };

    tokenFile = mkOption {
      type = nullOr str;
      default = null;
      description = ''
        File holding the default Admin Token (e.g. an agenix secret), used
        when neither `--token`/`--token-file` nor VOTA_ADMIN_TOKEN is given.
      '';
      example = "/run/agenix/vota-admin-token";
    };

    clientCertFile = mkOption {
      type = nullOr str;
      default = if hostCert != null then hostCert.chainFile else null;
      defaultText = literalMD "`osConfig.mine.tls.clientCert.files.<username>.chainFile` when the host holds a certificate for this user, else `null`";
      description = ''
        PEM file holding the TLS client certificate followed by its
        intermediate, presented when the proxy in front of Vota asks for one
        (`routes.vota.clientCert` gates `/admin`). Default for `--client-cert`
        (VOTA_CLIENT_CERT). Needs `clientKeyFile`. Defaults to this
        user's certificate on the host (`mine.tls.clientCert`); set null to
        send none.
      '';
    };

    clientKeyFile = mkOption {
      type = nullOr str;
      default = if hostCert != null then hostCert.keyFile else null;
      defaultText = literalMD "`osConfig.mine.tls.clientCert.files.<username>.keyFile` when the host holds a certificate for this user, else `null`";
      description = ''
        PEM file holding the private key of `clientCertFile`. Default for
        `--client-key` (VOTA_CLIENT_KEY). Defaults to this user's
        key on the host (`mine.tls.clientCert`); set null to send none.
      '';
    };
  };

  config =
    let
      cfg = config.home.mine.vota;

      # Only fills in the environment variables when they are unset; the
      # client itself prefers --url/--token/--token-file over them.
      wrapped = pkgs.symlinkJoin {
        name = "vota-wrapped";
        paths = [ cfg.package ];
        nativeBuildInputs = [ pkgs.makeWrapper ];
        postBuild = ''
          wrapProgram $out/bin/vota \
            ${optionalString (cfg.url != null) "--set-default VOTA_URL ${escapeShellArg cfg.url}"} \
            ${optionalString (cfg.clientCertFile != null) "--set-default VOTA_CLIENT_CERT ${escapeShellArg cfg.clientCertFile}"} \
            ${optionalString (cfg.clientKeyFile != null) "--set-default VOTA_CLIENT_KEY ${escapeShellArg cfg.clientKeyFile}"} \
            ${optionalString (cfg.tokenFile != null) ''--run ${escapeShellArg ''
              if [ -z "''${VOTA_ADMIN_TOKEN:-}" ] && [ -r ${escapeShellArg cfg.tokenFile} ]; then
                VOTA_ADMIN_TOKEN="$(< ${escapeShellArg cfg.tokenFile})"
                export VOTA_ADMIN_TOKEN
              fi
            ''}''}
        '';
      };
    in
    mkIf cfg.enable {
      assertions = [{
        assertion = (cfg.clientCertFile == null) == (cfg.clientKeyFile == null);
        message = "home.mine.vota: clientCertFile and clientKeyFile go together; the client refuses one without the other.";
      }];
      home.packages = [
        (if all (v: v == null) [ cfg.url cfg.tokenFile cfg.clientCertFile cfg.clientKeyFile ] then cfg.package else wrapped)
      ];
    };
}
