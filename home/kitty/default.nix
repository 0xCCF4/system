{ config
, lib
, osConfig
, mineSelf
, pkgs
, ...
}:
with lib;
with builtins;
{
  config =
    let
      shell = config.programs.fish;
      isWorkstation = mineSelf.lib.evalMissingOption osConfig "mine.presets.isWorkstation" false;
    in
    {
      programs.kitty = {
        enable = mkDefault isWorkstation;
        enableGitIntegration = mkDefault true;
        settings = {
          shell = mkIf shell.enable (mkDefault "${getExe shell.package}");
          disable_ligatures = "cursor";

          # Tab bar on top, always visible, with the active SSH host right-aligned (see tab_bar.py)
          tab_bar_edge = "top";
          tab_bar_min_tabs = 1;
          tab_bar_style = "custom";

          scrollback_pager =
            if config.programs.helix.enable then
              # strip all CSI (incl. colon sub-params like 38:2:r:g:b, which ansi2txt
              # mangles) and OSC sequences, then open the plain text in helix
              "${pkgs.writeShellScript "kitty-scrollback-hx" ''
                ${getExe pkgs.perl} -pe 's/\e\[[0-?]*[ -\/]*[@-~]//g; s/\e\][^\a\e]*(?:\a|\e\\)//g; s/\e[()][0-9A-Za-z]//g; s/\e[=>78]//g; s/\r//g' \
                  | ${getExe config.programs.helix.package}
              ''}"
            else
              "${getExe pkgs.less} --chop-long-lines --RAW-CONTROL-CHARS -N";
        };
        # coloured scrollback view (helix can't render ANSI colours)
        keybindings."ctrl+shift+alt+h" =
          "launch --stdin-source=@screen_scrollback --stdin-add-formatting --type=overlay ${getExe pkgs.less} --chop-long-lines --RAW-CONTROL-CHARS +G";
      };

      xdg.configFile."kitty/tab_bar.py" = mkIf config.programs.kitty.enable {
        source = ./tab_bar.py;
      };
    };
}
