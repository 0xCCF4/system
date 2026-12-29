# Declarative NSS databases (cert9.db/key4.db): Firefox profiles, the shared database of
# Chromium and Electron apps (~/.pki/nssdb), or any other. Each database lists the client
# certificates (PKCS#12 bundles) and CA certificates it should hold, and the user unit
# `nssdb.service` reconciles it against that:
#
# - An entry that is missing is imported, one whose certificate differs (compared by the
#   DER hash, a nickname proves nothing) is replaced: a renewal.
# - Entries of ours that are no longer configured are deleted. Ours are the ones with our
#   nickname prefixes (`mine-cert-<name>`, `mine-ca-<name>`): the user's own certificates
#   stay. A database dropped from the configuration loses its entries of ours too: the
#   unit remembers the databases it managed (`$XDG_STATE_HOME/mine-nssdb/databases`).
#
# The certificates are secrets (agenix), unreadable at build time, so the work happens in
# a user unit, not in the activation: once per boot, its failures in `systemctl --user
# status nssdb.service`, and rerun by the switch when an entry's `restartTriggers` change
# (e.g. the names of rekeyed secrets, mine.tls.clientCert.files.<user>.restartTriggers).
#
# Client certificates: the bundle must carry the issuing intermediate, the import puts it
# into the database with the leaf. Without it NSS (Firefox, Chromium) never offers the
# leaf, because it matches the leaf against the CA names of the server's certificate
# request. The leaf gets the trust flags `u,u,u` (a user certificate with its key here).
{ config
, lib
, pkgs
, ...
}:
with lib;
let
  cfg = config.home.mine.nssdb;

  # Absolute store paths: the unit's PATH is not the login shell's.
  certutil = getExe' pkgs.nss.tools "certutil";
  pk12util = getExe' pkgs.nss.tools "pk12util";
  openssl = getExe pkgs.openssl;

  certPrefix = "mine-cert-";
  caPrefix = "mine-ca-";

  dbNames = attrNames cfg.databases;

  # A database path as a shell word: relative ones are under $HOME.
  dbPathWord = path:
    if hasPrefix "/" path then escapeShellArg path else ''"$HOME"/${escapeShellArg path}'';

  # `openssl` reads the PKCS#12 passphrase from a file with `file:`, `pk12util` with `-w`,
  # so it never appears on a command line. Without a file the passphrase is empty, and
  # `pk12util` must be told (`-W ""`), or it prompts on a terminal the unit doesn't have.
  passinArg = entry: if entry.p12PasswordFile == null then "pass:" else "file:${entry.p12PasswordFile}";
  p12PasswordArgs = entry:
    if entry.p12PasswordFile == null then ''-W ""'' else "-w ${escapeShellArg entry.p12PasswordFile}";

  array = name: values: ''
    ${name}=(
      ${concatMapStringsSep "\n  " escapeShellArg values}
    )
  '';

  # One function per database: its entries as index-aligned arrays (no nickname or path
  # split into words), one import function per bundle (the passphrase flags differ and are
  # not one argument), then the common reconcile.
  dbFunction = index: name:
    let
      db = cfg.databases.${name};
      certNames = attrNames db.clientCerts;
      caNames = attrNames db.cas;
      importer = certIndex: certName:
        let entry = db.clientCerts.${certName}; in ''
          import_${toString index}_${toString certIndex}() {
            "$pk12util" -i ${escapeShellArg entry.p12File} -d "sql:$db" -K "" ${p12PasswordArgs entry} \
              || fail "could not import ${entry.p12File} into $db"
          }
        '';
    in
    ''
      ${concatStringsSep "\n" (imap0 importer certNames)}
      database_${toString index}() {
        db=${dbPathWord db.path}
        create=${if db.create then "yes" else "no"}
        ${array "nicknames" (map (n: certPrefix + n) certNames)}
        ${array "p12files" (map (n: db.clientCerts.${n}.p12File) certNames)}
        ${array "passins" (map (n: passinArg db.clientCerts.${n}) certNames)}
        ${array "importers" (genList (i: "import_${toString index}_${toString i}") (length certNames))}
        ${array "caNicknames" (map (n: caPrefix + n) caNames)}
        ${array "caFiles" (map (n: toString db.cas.${n}.file) caNames)}
        ${array "caTrusts" (map (n: db.cas.${n}.trust) caNames)}
        reconcileDb
      }
    '';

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
    mv=${getExe' pkgs.coreutils "mv"}
    mkdir=${getExe' pkgs.coreutils "mkdir"}
    chmod=${getExe' pkgs.coreutils "chmod"}
    dirname=${getExe' pkgs.coreutils "dirname"}

    warn() { echo "nssdb: $*" >&2; }
    fail() { echo "nssdb: $*" >&2; exit 1; }

    # Nicknames in $db. `certutil -L` prints a header, then one row per certificate: the
    # nickname padded to a column, the trust attributes in a second.
    certNicknames() {
      "$certutil" -L -d "sql:$db" 2>/dev/null \
        | "$awk" -F'  +' 'NF && $1 !~ /^Certificate Nickname/ && $1 !~ /^SSL,S\/MIME/ { print $1 }'
    }

    # Key labels, `< n> <type> <key id> <label>` per key. `pk12util -i` takes the friendly
    # name from the bundle (a nickname argument is ignored), and `--rename` renames the
    # certificate, not its key: the label that appears with an import is what to rename.
    keyLabels() {
      "$certutil" -K -d "sql:$db" 2>/dev/null \
        | "$awk" '/^< *[0-9]+> +[a-zA-Z]+ +[0-9a-fA-F]+ / { sub(/^< *[0-9]+> +[a-zA-Z]+ +[0-9a-fA-F]+ +/, ""); print }'
    }

    # DER hash of the first certificate of a PEM stream: the same form for a file, a
    # bundle's leaf and a stored certificate, whatever the PEM whitespace and headers.
    derHash() {
      "$openssl" x509 -outform DER | "$sha256sum" | "$awk" '{ print $1 }'
    }

    storedHash() {
      "$certutil" -L -d "sql:$db" -n "$1" -a 2>/dev/null | derHash || true
    }

    isDesired() {
      local nick
      for nick in "''${nicknames[@]}" "''${caNicknames[@]}"; do
        [ "$nick" = "$1" ] && return 0
      done
      return 1
    }

    syncClientCert() {
      local nick="$1" p12="$2" passin="$3" importer="$4"
      local want cas before after friendly

      [ -r "$p12" ] || fail "client certificate $p12 is not readable"
      want=$("$openssl" pkcs12 -in "$p12" -nokeys -clcerts -passin "$passin" | derHash || true)
      [ -n "$want" ] || fail "could not read a client certificate from $p12"
      cas=$("$openssl" pkcs12 -in "$p12" -nokeys -cacerts -passin "$passin" \
        | "$grep" -c -e '^-----BEGIN CERTIFICATE-----$' || true)
      [ "''${cas:-0}" -gt 0 ] \
        || fail "$p12 contains only the leaf, it would never be offered: include the issuing intermediate"

      if "$certutil" -L -d "sql:$db" -n "$nick" >/dev/null 2>&1; then
        if [ "$(storedHash "$nick")" = "$want" ]; then
          warn "keep $db: $nick"
        else
          # `-F` deletes the entry with its private key: the import starts from nothing
          "$certutil" -F -d "sql:$db" -n "$nick" || fail "could not delete $nick from $db"
          warn "replace $db: $nick"
          want=
        fi
      else
        warn "import $db: $nick"
        want=
      fi

      if [ -z "$want" ]; then
        before=$("$mktemp")
        after=$("$mktemp")
        keyLabels > "$before"
        "$importer"
        keyLabels > "$after"
        friendly=$("$grep" -F -x -v -f "$before" "$after" | "$awk" 'NR == 1')
        "$rm" -f "$before" "$after"
        [ -n "$friendly" ] || fail "imported $p12 into $db, but no new keyed entry appeared to rename to $nick"
        "$certutil" --rename -d "sql:$db" -n "$friendly" --new-n "$nick" \
          || fail "could not rename $friendly to $nick in $db"
      fi

      # SSL, S/MIME, object signing: `u` marks a user certificate with its key here, what
      # makes NSS offer it for client authentication. `-M` replaces the flags: idempotent.
      "$certutil" -M -d "sql:$db" -n "$nick" -t "u,u,u" || fail "could not set the trust flags of $nick in $db"
    }

    syncCa() {
      local nick="$1" file="$2" trust="$3" want

      [ -r "$file" ] || fail "CA certificate $file is not readable"
      want=$(derHash < "$file" || true)
      [ -n "$want" ] || fail "could not read a certificate from $file"

      if "$certutil" -L -d "sql:$db" -n "$nick" >/dev/null 2>&1; then
        if [ "$(storedHash "$nick")" = "$want" ]; then
          warn "keep $db: $nick"
          "$certutil" -M -d "sql:$db" -n "$nick" -t "$trust" || fail "could not set the trust flags of $nick in $db"
          return
        fi
        "$certutil" -D -d "sql:$db" -n "$nick" || fail "could not delete $nick from $db"
        warn "replace $db: $nick"
      else
        warn "import $db: $nick"
      fi
      "$certutil" -A -d "sql:$db" -n "$nick" -t "$trust" -a -i "$file" \
        || fail "could not import $file into $db"
    }

    # Delete our entries that are not configured (all of them in a database no longer
    # configured: the arrays are empty then). Client certificates go with their key (-F).
    pruneDb() {
      local nick
      certNicknames | while IFS= read -r nick; do
        case "$nick" in
          ${certPrefix}* | ${caPrefix}*) ;;
          *) continue ;;
        esac
        isDesired "$nick" && continue
        case "$nick" in
          ${certPrefix}*) "$certutil" -F -d "sql:$db" -n "$nick" < /dev/null || fail "could not delete $nick from $db" ;;
          *) "$certutil" -D -d "sql:$db" -n "$nick" < /dev/null || fail "could not delete $nick from $db" ;;
        esac
        warn "delete $db: $nick"
      done
    }

    reconcileDb() {
      local index

      if [ ! -f "$db/cert9.db" ]; then
        if [ "$create" != yes ]; then
          warn "skip $db: no database (create = false)"
          return
        fi
        "$mkdir" -p "$db"
        "$chmod" 700 "$db"
        "$certutil" -N --empty-password -d "sql:$db" || fail "could not create the NSS database $db"
      fi

      index=0
      while [ "$index" -lt "''${#nicknames[@]}" ]; do
        syncClientCert "''${nicknames[$index]}" "''${p12files[$index]}" "''${passins[$index]}" "''${importers[$index]}"
        index=$((index + 1))
      done
      index=0
      while [ "$index" -lt "''${#caNicknames[@]}" ]; do
        syncCa "''${caNicknames[$index]}" "''${caFiles[$index]}" "''${caTrusts[$index]}"
        index=$((index + 1))
      done

      pruneDb
      managed+=("$db")
    }

    ${concatStringsSep "\n" (imap0 dbFunction dbNames)}

    state="''${XDG_STATE_HOME:-$HOME/.local/state}/mine-nssdb/databases"
    managed=()
    ${concatStringsSep "\n" (genList (i: "database_${toString i}") (length dbNames))}

    # databases managed by the last run that are no longer configured: remove our entries
    if [ -f "$state" ]; then
      while IFS= read -r db <&3; do
        [ -n "$db" ] || continue
        for current in "''${managed[@]}"; do
          [ "$current" = "$db" ] && continue 2
        done
        [ -f "$db/cert9.db" ] || continue
        nicknames=()
        caNicknames=()
        warn "no longer configured: $db"
        pruneDb
      done 3< "$state"
    fi
    "$mkdir" -p "$("$dirname" "$state")"
    printf '%s\n' "''${managed[@]}" > "$state.tmp"
    "$mv" -f "$state.tmp" "$state"
  '';
in
{
  options.home.mine.nssdb = with types; {
    databases = mkOption {
      default = { };
      description = ''
        NSS databases to manage, keyed by any name. `nssdb.service` brings each in line
        with its `clientCerts` and `cas`, and removes our entries (nickname prefixes
        `${certPrefix}`, `${caPrefix}`) that are not configured.
      '';
      example = literalExpression ''
        {
          chromium = {
            path = ".pki/nssdb";
            clientCerts.laptop.p12File = "/run/agenix/client.p12";
          };
        }
      '';
      type = attrsOf (submodule {
        options = {
          path = mkOption {
            type = str;
            example = ".pki/nssdb";
            description = "Directory of the database (cert9.db, key4.db), relative to $HOME unless absolute.";
          };

          create = mkOption {
            type = bool;
            default = true;
            description = "Create the database (empty password) if it does not exist, else skip it.";
          };

          clientCerts = mkOption {
            default = { };
            description = "Client certificates, keyed by name: nickname `${certPrefix}<name>`.";
            type = attrsOf (submodule {
              options = {
                p12File = mkOption {
                  type = str;
                  example = "/run/agenix/client.p12";
                  description = ''
                    PKCS#12 bundle with the leaf, the issuing intermediate and the key (an
                    agenix secret). A string, not a path: a path would copy the secret into
                    the Nix store.
                  '';
                };
                p12PasswordFile = mkOption {
                  type = nullOr str;
                  default = null;
                  description = "File holding the bundle's passphrase; null: an empty one.";
                };
                restartTriggers = mkOption {
                  type = listOf str;
                  default = [ ];
                  description = ''
                    Values that change with the bundle (e.g. the names of its rekeyed
                    secrets): a change reruns nssdb.service on the switch.
                  '';
                };
              };
            });
          };

          cas = mkOption {
            default = { };
            description = "CA certificates (PEM), keyed by name: nickname `${caPrefix}<name>`.";
            type = attrsOf (submodule {
              options = {
                file = mkOption {
                  type = either path str;
                  description = "PEM file of the certificate (public: a path in the store is fine).";
                };
                trust = mkOption {
                  type = str;
                  default = "C,,";
                  example = "CT,C,C";
                  description = ''
                    `certutil -t` trust flags, SSL,S/MIME,object signing. `C`: a trusted CA
                    for server certificates (the default, TLS only).
                  '';
                };
              };
            });
          };
        };
      });
    };
  };

  config = mkIf (cfg.databases != { }) {
    systemd.user.services.nssdb = {
      Unit = {
        Description = "Reconcile the managed NSS databases (certificates and keys)";
        # the bundles' triggers and the CA files: a change reruns the unit on the switch
        X-Restart-Triggers = unique (concatMap
          (db: concatMap (c: c.restartTriggers) (attrValues db.clientCerts)
            ++ map (ca: "${ca.file}") (attrValues db.cas))
          (attrValues cfg.databases));
      };
      Service = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = "${pkgs.writeShellScript "nssdb" script}";
      };
      Install.WantedBy = [ "default.target" ];
    };
  };
}
