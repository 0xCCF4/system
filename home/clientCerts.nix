# TLS client certificates for Firefox, imported into the NSS database inside
# each Firefox profile directory.
#
# Firefox needs no trust anchor for client authentication: the server verifies
# the chain, not the browser. What Firefox does need is the issuing intermediate
# in the profile database, with any trust. It uses that certificate to match the
# leaf to the CA names in the server's certificate request, and to send the
# chain. Without it Firefox offers no certificate at all. The PKCS#12 bundle
# holds the leaf, the intermediate and the key, and `pk12util -i` imports the
# intermediate along with the leaf, so no `certutil -A` and no Firefox
# certificate policy is needed. The import refuses a bundle that holds only the
# leaf.
#
# The certificates are issued offline and delivered by agenix. A PKCS#12 file
# cannot be read at build time, so the import runs in the systemd user unit
# `client-certs.service`, not in a home-manager activation step. Three reasons:
#
# - The unit runs once per boot instead of on every switch.
# - Its failures show up in `systemctl --user status client-certs.service` and the
#   journal, not as a failed activation.
# - A renewed certificate is taken over by `systemctl --user restart
#   client-certs.service`.
#
# The script reconciles each database against the configuration instead of
# skipping a finished import: a nickname that already exists is no proof that its
# content is current. For every entry it compares the DER hash of the leaf in the
# bundle with the DER hash of the stored certificate. When the two differ, it
# replaces the entry. It also deletes the entries that are no longer configured.
#
# A missing file makes the unit fail with a message, so the status names the
# problem. The agenix secrets under `/run/agenix` exist by the time
# `default.target` is reached, so no ordering against agenix is needed.
#
# By default the one entry is this user's certificate on the host
# (`mine.tls.clientCert.files.<user>`, see nixos/tls.nix). A user without a
# certificate on the host gets no entry and so no unit at all.
{ config
, lib
, pkgs
, osConfig
, ...
}:
with lib;
let
  cfg = config.home.mine.clientCerts;

  # This user's client certificate on this host, null when it has none. `or`
  # also covers a missing osConfig.
  hostCert = osConfig.mine.tls.clientCert.files.${config.home.username} or null;

  # Absolute store paths: the unit's PATH is not the login shell's.
  certutil = getExe' pkgs.nss.tools "certutil";
  pk12util = getExe' pkgs.nss.tools "pk12util";
  openssl = getExe pkgs.openssl;

  # The Firefox profiles home-manager creates live in profilesPath/<profile.path>
  # (`profile.path` defaults to the profile name), each with its own cert9.db and
  # key4.db. Reading the option instead of hardcoding names covers every profile.
  dbDirs = optionals config.programs.firefox.enable
    (map
      (profile: "${config.programs.firefox.profilesPath}/${profile.path}")
      (attrValues config.programs.firefox.profiles));

  # One import per entry that holds a bundle.
  bundles = filterAttrs (_: entry: entry.p12File != null) cfg.entries;
  bundleNames = attrNames bundles;

  # Nicknames in the database are ours, so the script can tell its own entries
  # from the user's. `pk12util -i` takes the friendly name from the bundle and
  # ignores any nickname argument, so the import is followed by `certutil
  # --rename` to this name.
  prefix = "mine-cert-";
  nickname = name: "${prefix}${name}";

  # `openssl` reads the PKCS#12 passphrase from a file with `file:`. Without a
  # passphrase file the passphrase is empty.
  passinArg = entry:
    if entry.p12PasswordFile == null then
      "pass:"
    else
      "file:${entry.p12PasswordFile}";

  # `pk12util` reads the passphrase from a file with `-w`, so the passphrase never
  # appears on a command line. Without a passphrase file it gets an empty
  # passphrase with `-W ""`: without either flag it prompts on the terminal, which
  # fails in a unit without a terminal.
  p12PasswordArgs = entry:
    if entry.p12PasswordFile == null then
      ''-W ""''
    else
      "-w ${escapeShellArg entry.p12PasswordFile}";

  # One generated function per entry: only the passphrase flags differ, and they
  # are not one argument, so the import call cannot be held in a list.
  importer = index: entry: ''
    import_${toString index}() {
      "$pk12util" -i ${escapeShellArg entry.p12File} -d "sql:$db" -K "" ${p12PasswordArgs entry} \
        || fail "could not import ${entry.p12File} into $db"
    }
  '';

  # The per-entry arguments, index-aligned with the importer functions so that no
  # nickname or path is split into words.
  importers = genList (index: "import_${toString index}") (length bundleNames);
  p12Files = map (name: bundles.${name}.p12File) bundleNames;
  passins = map (name: passinArg bundles.${name}) bundleNames;
  nicknames = map nickname bundleNames;

  script = ''
    set -eu

    certutil=${certutil}
    pk12util=${pk12util}
    openssl=${openssl}
    sha256sum=${getExe' pkgs.coreutils "sha256sum"}
    awk=${getExe' pkgs.gawk "awk"}
    grep=${getExe pkgs.gnugrep}
    mktemp=${getExe' pkgs.coreutils "mktemp"}
    rm=${getExe' pkgs.coreutils "rm"}
    mkdir=${getExe' pkgs.coreutils "mkdir"}
    chmod=${getExe' pkgs.coreutils "chmod"}

    warn() {
      echo "client certificates: $*" >&2
    }

    fail() {
      echo "client certificates: $*" >&2
      exit 1
    }

    # Bash arrays: the per-entry arguments stay quoted, so a nickname or a path
    # with a space survives.
    nicknames=(
      ${concatMapStringsSep "\n  " escapeShellArg nicknames}
    )
    p12files=(
      ${concatMapStringsSep "\n  " escapeShellArg p12Files}
    )
    passins=(
      ${concatMapStringsSep "\n  " escapeShellArg passins}
    )
    importers=(
      ${concatMapStringsSep "\n  " escapeShellArg importers}
    )

    ${concatStringsSep "\n" (imap0 (index: name: importer index bundles.${name}) bundleNames)}

    # Nicknames of the certificates in the current database. `certutil -L` prints
    # a header, then one row per certificate: the nickname, padded to a column,
    # and the trust attributes in a second column. `$db` comes from `importDb`,
    # which owns the loop.
    certNicknames() {
      "$certutil" -L -d "sql:$db" 2>/dev/null \
        | "$awk" -F'  +' 'NF && $1 !~ /^Certificate Nickname/ && $1 !~ /^SSL,S\/MIME/ { print $1 }'
    }

    # Key labels. `--rename` renames the certificate but not its private key, so
    # these are not the nicknames; they are what tells the script which label the
    # bundle brought, because `pk12util -i` takes the friendly name from the
    # bundle and ignores a nickname argument. `certutil -K` prints one line per
    # key, `< n> <type> <key id> <label>`.
    keyLabels() {
      "$certutil" -K -d "sql:$db" 2>/dev/null \
        | "$awk" '/^< *[0-9]+> +[a-zA-Z]+ +[0-9a-fA-F]+ / { sub(/^< *[0-9]+> +[a-zA-Z]+ +[0-9a-fA-F]+ +/, ""); print }'
    }

    # DER hash of the first certificate of a PEM stream: one form for the leaf in
    # the bundle and for the stored certificate, so the comparison ignores PEM
    # whitespace and headers.
    derHash() {
      "$openssl" x509 -outform DER | "$sha256sum" | "$awk" '{ print $1 }'
    }

    isDesired() {
      local nick
      for nick in "''${nicknames[@]}"; do
        if [ "$nick" = "$1" ]; then
          return 0
        fi
      done
      return 1
    }

    # Bring one entry in one database in line with the bundle. A nickname that is
    # present proves nothing: the certificate behind it may be the one that the
    # bundle replaced.
    syncEntry() {
      local nick="$1" p12="$2" passin="$3" importer="$4"
      local want cas stored present before after friendly

      [ -r "$p12" ] || fail "client certificate $p12 is not readable"
      want=$("$openssl" pkcs12 -in "$p12" -nokeys -clcerts -passin "$passin" | derHash || true)
      [ -n "$want" ] || fail "could not read a client certificate from $p12"

      # Firefox offers the leaf only when the issuing intermediate is in the
      # database too, and the import is what puts it there. A bundle with the
      # leaf alone would import cleanly and never be offered.
      cas=$("$openssl" pkcs12 -in "$p12" -nokeys -cacerts -passin "$passin" \
        | "$grep" -c -e '^-----BEGIN CERTIFICATE-----$' || true)
      [ "''${cas:-0}" -gt 0 ] \
        || fail "$p12 contains only the leaf; Firefox would never offer it — include the issuing intermediate"

      present=no
      stored=
      if "$certutil" -L -d "sql:$db" -n "$nick" >/dev/null 2>&1; then
        present=yes
        stored=$("$certutil" -L -d "sql:$db" -n "$nick" -a | derHash || true)
      fi

      if [ "$present" = yes ] && [ "$stored" = "$want" ]; then
        warn "keep $db: $nick"
      else
        if [ "$present" = yes ]; then
          # A different leaf under our nickname is a renewal. `-F` deletes the
          # entry with its private key, so the import below starts from nothing.
          "$certutil" -F -d "sql:$db" -n "$nick" \
            || fail "could not delete $nick from $db"
          warn "replace $db: $nick"
        else
          warn "import $db: $nick"
        fi

        # The name that appears between the two listings is the friendly name
        # from the bundle, which `--rename` needs as `-n`.
        before=$("$mktemp")
        after=$("$mktemp")
        keyLabels > "$before"
        "$importer"
        keyLabels > "$after"
        friendly=$("$grep" -F -x -v -f "$before" "$after" | "$awk" 'NR == 1')
        "$rm" -f "$before" "$after"
        [ -n "$friendly" ] \
          || fail "imported $p12 into $db, but no new keyed entry appeared to rename to $nick"
        "$certutil" --rename -d "sql:$db" -n "$friendly" --new-n "$nick" \
          || fail "could not rename $friendly to $nick in $db"
      fi

      # `-t` takes three comma-separated fields: SSL, S/MIME, object signing. `u`
      # in the SSL field marks a personal certificate whose private key is in this
      # database, and that user bit is what makes Firefox offer the certificate
      # for TLS client authentication. `p` (peer) trusts it as a server
      # certificate and `C` (CA) as an issuer, and neither applies to a client
      # leaf. Setting it again is idempotent: `-M` replaces the trust attributes.
      "$certutil" -M -d "sql:$db" -n "$nick" -t "u,u,u" \
        || fail "could not set the trust flags of $nick in $db"
    }

    # Delete the entries this configuration no longer holds. Only the entries with
    # our prefix are ours: the user's own certificates stay.
    pruneDb() {
      local nick
      certNicknames | while IFS= read -r nick; do
        case "$nick" in
          ${prefix}*) ;;
          *) continue ;;
        esac
        if isDesired "$nick"; then
          continue
        fi
        "$certutil" -F -d "sql:$db" -n "$nick" \
          || fail "could not delete $nick from $db"
        warn "delete $db: $nick"
      done
    }

    importDb() {
      local db="$1" index=0

      if [ ! -f "$db/cert9.db" ]; then
        "$mkdir" -p "$db"
        "$chmod" 700 "$db"
        "$certutil" -N --empty-password -d "sql:$db" \
          || fail "could not create the NSS database $db"
      fi

      while [ "$index" -lt "''${#nicknames[@]}" ]; do
        syncEntry "''${nicknames[$index]}" "''${p12files[$index]}" "''${passins[$index]}" "''${importers[$index]}"
        index=$((index + 1))
      done

      pruneDb
    }

    ${concatMapStringsSep "\n" (dir: ''importDb "$HOME"/${escapeShellArg dir}'') dbDirs}
  '';

  scriptFile = pkgs.writeShellScript "client-certs" script;
in
{
  options.home.mine.clientCerts = with types; {
    enable = mkOption {
      type = bool;
      default = cfg.entries != { };
      defaultText = literalExpression "config.home.mine.clientCerts.entries != { }";
      description = ''
        Import TLS client certificates into the NSS databases of every Firefox
        profile, so Firefox can answer a server's client-certificate request
        (`ssl_verify_client` on the reverse proxy). Each entry of
        `home.mine.clientCerts.entries` is imported with the intermediate its
        bundle carries. Firefox needs no trusted authority for this: the server
        verifies the chain.
      '';
    };

    entries = mkOption {
      type = attrsOf (submodule ({ ... }: {
        options = {
          p12File = mkOption {
            type = nullOr str;
            description = ''
              File holding the PKCS#12 bundle: the client leaf certificate, the
              intermediate certificate and the private key (an agenix secret).

              A string, not a path: `types.path` would copy the secret into the
              Nix store.
            '';
            example = "/run/agenix/caldav-client.p12";
          };

          p12PasswordFile = mkOption {
            type = nullOr str;
            default = null;
            description = ''
              File holding the passphrase of `p12File`, passed to `pk12util -w`
              so it stays off the command line (an agenix secret). Null means the
              PKCS#12 has an empty passphrase.
            '';
            example = "/run/agenix/caldav-client-p12-password";
          };
        };
      }));
      # Named after the host, as the per-host entries were before, so an
      # existing database keeps its nickname instead of a delete and reimport.
      # One certificate per user per host, and each user has their own NSS
      # databases, so the host name does not clash between users.
      default = optionalAttrs (hostCert != null) {
        ${osConfig.networking.hostName or "host"} = { inherit (hostCert) p12File; };
      };
      defaultText = literalMD ''
        `{ <hostname> = { p12File = osConfig.mine.tls.clientCert.files.<username>.p12File; }; }`
        when the host holds a certificate for this user, else `{ }`.
      '';
      description = ''
        Certificates to import, keyed by certificate name. Defaults to this
        user's certificate on the host (`mine.tls.clientCert`). The entry name
        decides the nickname in the database: `mine-cert-<name>`.
      '';
    };
  };

  config = mkIf (cfg.enable && bundles != { }) {
    assertions = [
      {
        assertion = all (entry: entry.p12File != null) (attrValues cfg.entries);
        message = "home.mine.clientCerts.entries: every entry needs a p12File, because the import reads the PKCS#12 bundle.";
      }
    ];

    systemd.user.services.client-certs = {
      Unit = {
        Description = "Import TLS client certificates into the Firefox NSS databases";
      };
      Service = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = "${scriptFile}";
      };
      Install.WantedBy = [ "default.target" ];
    };
  };
}
