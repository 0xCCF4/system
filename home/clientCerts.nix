# TLS client certificates in the NSS databases of the browser-like clients: every Firefox
# profile, and with `sharedDb` the shared database of Chromium and Electron apps
# (`~/.pki/nssdb`, e.g. the Bitwarden desktop app). The databases are managed by
# home/nssdb.nix (`nssdb.service`): imported, replaced on renewal, deleted when dropped.
#
# Firefox needs no trust anchor for client authentication (the server verifies the chain),
# but the issuing intermediate in the database: the PKCS#12 bundle carries it and the
# import puts it there. Electron apps that don't handle `select-client-certificate`
# (Bitwarden) send the first matching certificate of the shared database, which needs an
# empty password (nssdb creates it so): keep one matching certificate there.
#
# By default the one entry is this user's certificate on the host
# (`mine.tls.clientCert.files.<user>`, see nixos/tls.nix), rerun on its renewal.
{ config
, lib
, osConfig
, ...
}:
with lib;
let
  cfg = config.home.mine.clientCerts;

  # This user's client certificate on this host, null when it has none. `or` also covers
  # a missing osConfig.
  hostCert = osConfig.mine.tls.clientCert.files.${config.home.username} or null;

  # The Firefox profiles home-manager creates live in profilesPath/<profile.path>, each
  # with its own cert9.db and key4.db. Relative to $HOME, as nssdb takes them.
  firefoxDbs = optionalAttrs config.programs.firefox.enable (mapAttrs'
    (name: profile: nameValuePair "firefox-${name}" {
      path = "${removePrefix "${config.home.homeDirectory}/" config.programs.firefox.profilesPath}/${profile.path}";
    })
    config.programs.firefox.profiles);

  sharedDbs = optionalAttrs cfg.sharedDb { shared.path = ".pki/nssdb"; };

  certs = mapAttrs (_: entry: { inherit (entry) p12File p12PasswordFile restartTriggers; }) cfg.entries;
in
{
  options.home.mine.clientCerts = with types; {
    enable = mkOption {
      type = bool;
      default = cfg.entries != { };
      defaultText = literalExpression "config.home.mine.clientCerts.entries != { }";
      description = ''
        Import the TLS client certificates of `entries` into the NSS database of every
        Firefox profile (and the shared one with `sharedDb`), so the clients can answer a
        server's client-certificate request.
      '';
    };

    sharedDb = mkOption {
      type = bool;
      default = false;
      description = ''
        Also import them into the shared NSS database `~/.pki/nssdb`, the one Chromium
        and Electron apps read (Chromium uses it whenever it exists).
      '';
    };

    entries = mkOption {
      type = attrsOf (submodule {
        options = {
          p12File = mkOption {
            type = str;
            description = ''
              File holding the PKCS#12 bundle: the client leaf certificate, the
              intermediate certificate and the private key (an agenix secret). A string,
              not a path: `types.path` would copy the secret into the Nix store.
            '';
            example = "/run/agenix/caldav-client.p12";
          };

          p12PasswordFile = mkOption {
            type = nullOr str;
            default = null;
            description = "File holding the passphrase of `p12File`; null: an empty one.";
          };

          restartTriggers = mkOption {
            type = listOf str;
            default = [ ];
            description = "Values that change with the bundle: a change reimports on the switch.";
          };
        };
      });
      # Named after the host, as the entries always were: an existing database keeps its
      # nickname (mine-cert-<host>) instead of a delete and reimport.
      default = optionalAttrs (hostCert != null) {
        ${osConfig.networking.hostName or "host"} = {
          inherit (hostCert) p12File restartTriggers;
        };
      };
      defaultText = literalMD ''
        `{ <hostname> = { inherit (osConfig.mine.tls.clientCert.files.<username>) p12File restartTriggers; }; }`
        when the host holds a certificate for this user, else `{ }`.
      '';
      description = ''
        Certificates to import, keyed by certificate name (nickname `mine-cert-<name>`).
        Defaults to this user's certificate on the host (`mine.tls.clientCert`).
      '';
    };
  };

  config = mkIf (cfg.enable && cfg.entries != { }) {
    home.mine.nssdb.databases = mapAttrs (_: db: db // { clientCerts = certs; }) (firefoxDbs // sharedDbs);
  };
}
