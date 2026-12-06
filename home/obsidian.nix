{ config
, pkgs
, lib
, ...
}:
with lib;
{
  imports = [
    ./persistence.nix
    ./traits.nix
  ];

  options.home.mine = with types; {
    obsidian.enable = mkOption {
      type = bool;
      default = config.home.mine.traits.hasOffice;
      description = "Enable Obsidian";
    };
    obsidian.autostart = mkOption {
      type = bool;
      default = true;
      description = "Enable autostart for Obsidian";
    };
  };

  config = lib.mkIf config.home.mine.obsidian.enable {
    home.mine.persistence.cache.directories = [
      ".config/obsidian"
    ];

    home.packages = [ pkgs.obsidian ];

    home.mine.unfree.allowList = [ "obsidian" ];

    home.mine.autostart = mkIf config.home.mine.obsidian.autostart [ pkgs.obsidian ];

    home.activation.obsidianNoAutoUpdate = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
      obsidianDir="${config.xdg.configHome}/obsidian"
      obsidianJson="$obsidianDir/obsidian.json"
      run mkdir -p "$obsidianDir"
      if [ -s "$obsidianJson" ]; then
        if obsidianTmp="$(${getExe pkgs.jq} '.updateDisabled = true' "$obsidianJson")"; then
          printf '%s\n' "$obsidianTmp" > "$obsidianJson"
        else
          warnEcho "$obsidianJson is not valid JSON, leaving Obsidian auto-update untouched"
        fi
      else
        echo '{"updateDisabled":true}' > "$obsidianJson"
      fi
      for f in "$obsidianDir"/obsidian-*.asar; do
        if [ -e "$f" ]; then run rm -f "$f"; fi
      done
    '';
  };
}
