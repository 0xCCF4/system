{ config
, lib
, pkgs
, osConfig
, mineSelf
, ...
}:
with lib;
let
  cfg = config.home.mine.bitwarden;
  isWorkstation = mineSelf.lib.evalMissingOption osConfig "mine.presets.isWorkstation" false;
  serverUrl = "https://${mineSelf.nixosConfigurations.arca.config.mine.services.vaultwarden.domain}";

  hostCert = osConfig.mine.tls.clientCert.files.${config.home.username} or null;
  rbwClientCert = "/run/user/${toString osConfig.users.users.${config.home.username}.uid}/rbw-client-cert.pem";

  # bw has no client-certificate option, but its requests go through node-fetch v2 without
  # an agent (unless a proxy is set), so through Node's https.globalAgent: a preload gives
  # that agent the certificate and key (chain and key files, read when bw starts).
  bwClientCertPreload = pkgs.writeText "bw-client-cert.js" ''
    const https = require("https");
    const fs = require("fs");
    https.globalAgent.options.cert = fs.readFileSync(process.env.BW_CLIENT_CERT_CHAIN);
    https.globalAgent.options.key = fs.readFileSync(process.env.BW_CLIENT_CERT_KEY);
  '';
  bitwardenCli =
    if hostCert == null then pkgs.bitwarden-cli
    else
      pkgs.symlinkJoin {
        name = "bitwarden-cli-client-cert";
        paths = [ pkgs.bitwarden-cli ];
        nativeBuildInputs = [ pkgs.makeWrapper ];
        postBuild = ''
          wrapProgram $out/bin/bw \
            --set BW_CLIENT_CERT_CHAIN ${escapeShellArg hostCert.chainFile} \
            --set BW_CLIENT_CERT_KEY ${escapeShellArg hostCert.keyFile} \
            --prefix NODE_OPTIONS " " "--require=${bwClientCertPreload}"
        '';
        inherit (pkgs.bitwarden-cli) meta;
      };

  # rbw's local vault cache. Entry metadata is plaintext JSON with the secrets
  # encrypted, so whether an entry *has* a TOTP secret can be read without
  # decrypting anything (rbw has no list field for it, and `rbw code` per entry
  # would decrypt the whole vault once per entry). Mirrors rbw's dirs::db_file:
  # <cache>/rbw/<percent-encoded base_url>:<email>.json
  rbwDbFileName = "${replaceStrings [ "%" ":" "/" ] [ "%25" "%3A" "%2F" ] serverUrl}:${cfg.email}.json";

  # Formats `rbw list --fields id,name,user` into aligned rows: a display column
  # (padded name + user, for the selector to show/search) followed by the entry
  # id and the kind of secret to copy (password or totp) as hidden fields.
  # Entries whose id is listed in the file `$1` get an extra TOTP row.
  rbwListFormatAwk = pkgs.writeShellScript "rbw-list-format" ''
    awk -F'\t' '
      NR == FNR { if ($1 != "") totp[$1] = 1; next }
      { id[++n] = $1; name[n] = $2; user[n] = $3; if (length($2) > w) w = length($2) }
      END {
        for (i = 1; i <= n; i++) {
          printf "%-*s  %s\t%s\tpassword\n", w, name[i], user[i], id[i]
          if (id[i] in totp)
            printf "%-*s  %s [TOTP]\t%s\ttotp\n", w, name[i], user[i], id[i]
        }
      }
    ' "$1" -
  '';

  # Copies the password (`$2` = password) or current TOTP code (`$2` = totp) of
  # the entry with id `$1` to the clipboard, then clears it again after 30s --
  # but only if the clipboard still holds exactly what we put there, so we
  # don't clobber something copied since.
  rbwCopyClear = pkgs.writeShellScript "rbw-copy-clear" ''
    set -euo pipefail

    id="$1"
    kind="$2"

    if [ "$kind" = "totp" ]; then
      secret="$(rbw code "$id")"
    else
      secret="$(rbw get "$id")"
    fi

    printf '%s' "$secret" | wl-copy

    (
      sleep 30
      if [ "$(wl-paste -n 2>/dev/null)" = "$secret" ]; then
        wl-copy --clear
      fi
    ) >/dev/null 2>&1 &
    disown
  '';

  rbwPicker = pkgs.writeShellApplication {
    name = "rbw-picker";
    runtimeInputs = [ pkgs.rbw pkgs.gawk pkgs.jq pkgs.fzf pkgs.wl-clipboard config.programs.rofi.package ];
    text = ''
      if [ $# -ne 1 ] || { [ "$1" != "rofi" ] && [ "$1" != "fzf" ]; }; then
        echo "Usage: rbw-picker <rofi|fzf>" >&2
        exit 1
      fi
      selector="$1"

      if ! rbw unlocked >/dev/null 2>&1; then
        rbw unlock
      fi

      # Ids of entries with a TOTP secret; empty (so no TOTP rows) if the cache
      # is missing or its format changed.
      db="''${XDG_CACHE_HOME:-$HOME/.cache}/rbw/${rbwDbFileName}"
      # (`?`: data is a bare string for some types, e.g. "SecureNote")
      totpIds="$(jq -r '.entries[] | select(.data.Login?.totp? != null) | .id' "$db" 2>/dev/null || true)"

      formatted="$(rbw list --fields id,name,user | ${rbwListFormatAwk} <(printf '%s\n' "$totpIds"))"

      if [ "$selector" = "rofi" ]; then
        selection="$(echo "$formatted" | rofi -dmenu -i -p 'rbw>' -display-columns 1 -display-column-separator '\t')"
      else
        selection="$(echo "$formatted" | fzf -i --delimiter='\t' --with-nth=1 --prompt='rbw> ')"
      fi

      if [ -z "$selection" ]; then
        exit 0
      fi

      IFS=$'\t' read -r _ id kind <<< "$selection"

      ${rbwCopyClear} "$id" "$kind"
    '';
  };

in
{
  imports = [ ./persistence.nix ];

  options.home.mine.bitwarden = {
    enable = mkOption {
      type = types.bool;
      default = isWorkstation;
      description = ''
        Install rbw, the official bw CLI, and the official Bitwarden
        desktop app, pointed at the self-hosted Vaultwarden server.
      '';
    };

    email = mkOption {
      type = types.str;
      description = ''
        The email address to log in to the Vaultwarden server with.

        rbw's config file is managed declaratively (a read-only symlink into
        the Nix store), so this cannot be set imperatively via
        `rbw config set email`.
      '';
    };

    pickerPackage = mkOption {
      type = types.package;
      internal = true;
      readOnly = true;
      default = rbwPicker;
      description = ''
        The rbw-picker package (`rbw-picker <rofi|fzf>`), exposed so other
        modules (e.g. keybindings) can reference its executable.
      '';
    };
  };

  config = mkIf cfg.enable {
    programs.rbw.enable = true;
    # the desktop app (Electron) sends the first matching client certificate of the shared
    # NSS database, it can't pick one itself (home/clientCerts.nix)
    home.mine.clientCerts.sharedDb = mkDefault (hostCert != null);

    xdg.configFile."rbw/config.json".text = builtins.toJSON ({
      email = cfg.email;
      base_url = serverUrl;
      pinentry = getExe pkgs.pinentry-rofi;
      lock_timeout = 3600;
    } // optionalAttrs (hostCert != null) {
      client_cert_path = rbwClientCert;
    });

    systemd.user.services.rbw-client-cert = mkIf (hostCert != null) {
      Unit = {
        Description = "rbw's TLS client certificate (key and chain in one PEM)";
        X-Restart-Triggers = hostCert.restartTriggers;
      };
      Install.WantedBy = [ "default.target" ];
      Service = {
        Type = "oneshot";
        RemainAfterExit = true;
        UMask = "0077";
        ExecStart = "${pkgs.writeShellScript "rbw-client-cert" ''
          set -eu
          ${getExe' pkgs.coreutils "cat"} ${escapeShellArg hostCert.keyFile} ${escapeShellArg hostCert.chainFile} > ${rbwClientCert}.tmp
          ${getExe' pkgs.coreutils "mv"} -f ${rbwClientCert}.tmp ${rbwClientCert}
        ''}";
        ExecStop = "${getExe' pkgs.coreutils "rm"} -f ${rbwClientCert}";
      };
    };

    home.mine.persistence.data.directories = [
      ".config/Bitwarden"
      ".config/Bitwarden CLI"
    ];

    home.packages = [
      bitwardenCli
      pkgs.bitwarden-desktop
      rbwPicker
    ];

    # bw refuses to change the server while logged in ("Logout required before server
    # config update", exit 1), also to the same URL: only set it when it differs, and
    # only warn when that fails, so a logged-in bw doesn't fail the whole activation.
    home.activation.bwConfigServer = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
      bwCurrentServer="$(${getExe pkgs.bitwarden-cli} config server 2>/dev/null || true)"
      if [ "''${bwCurrentServer%/}" != ${escapeShellArg serverUrl} ]; then
        run ${getExe pkgs.bitwarden-cli} config server ${serverUrl} \
          || warnEcho "bw server is $bwCurrentServer, not ${serverUrl}: run 'bw logout', then activate again"
      fi
    '';
  };
}
