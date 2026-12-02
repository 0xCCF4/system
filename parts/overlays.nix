{ inputs, withSystem, ... }: {
  flake.overlays.default =
    final: prev:
    let
      system = prev.stdenv.hostPlatform.system;
    in
    (withSystem system ({ config, ... }: config.packages))
    // {
      timetrax = inputs.timetrax.packages.${system}.default;
      # cargoSetupHook sets ZSTD_SYS_USE_PKG_CONFIG, but frostx's own package
      # has neither zstd nor pkg-config, so its build script panics.
      frostx = inputs.frostx.packages.${system}.default.overrideAttrs (old: {
        nativeBuildInputs = (old.nativeBuildInputs or [ ]) ++ [ final.pkg-config ];
        buildInputs = (old.buildInputs or [ ]) ++ [ final.zstd ];
      });
      vota = inputs.vota.packages.${system}.default;
      zrb = inputs.zrb.packages.${system}.default;

      # box bundles claude-code, which is unfree. It is built here and not in perSystem
      # so that this pkgs decides: a host admits claude-code through mine.unfree.allowList.
      box = final.callPackage ../pkgs/box { };

      waybar = prev.waybar.overrideAttrs (old: {
        patches = (old.patches or [ ]) ++ [
          ./patches/waybar-mpris-ellipsize.patch
          ./patches/waybar-battery-no-charging-tint.patch
        ];
      });

      # davmail.folderIds, see home/davmail.nix
      davmail = prev.davmail.overrideAttrs (old: {
        patches = (old.patches or [ ]) ++ [
          ./patches/davmail-folder-id-map.patch
        ];
      });

      todoman = prev.todoman.overrideAttrs (old: {
        # `todo list --sort deadline`: overdue, today, upcoming, undated;
        # each by priority then due (same grouping as the waybar todo tooltip).
        patches = (old.patches or [ ]) ++ [
          ./patches/todoman-sort-deadline.patch
        ];
        sphinxBuilders = "singlehtml man";
        preInstallSphinx = ''
          rm -rf .sphinx/man/man/_static/
        '';
      });

      # See the assertions in nixos/hyprland.nix for why this is safe only
      # as long as Flatpak/Linyaps are never installed on this system.
      # xdp-app-info-linyaps.c has the identical bug/fix as
      # xdp-app-info-flatpak.c (it's a near-copy, per its own "this
      # implementation refers to flatpak" comment) -- both need patching,
      # since app-kind detection tries Flatpak, then Snap, then Linyaps
      # before falling back to Host, and each one hard-fails independently
      # on the same /proc/<pid>/root EACCES.
      xdg-desktop-portal = prev.xdg-desktop-portal.overrideAttrs (old: {
        patches = (old.patches or [ ]) ++ [
          ../nixos/xdg-desktop-portal-eacces-fallthrough.patch
          ../nixos/xdg-desktop-portal-eacces-fallthrough-linyaps.patch
        ];
      });
      # todo: need to change this to xdg-desktop-portal-unsafe, then set it inside module to be used instead of normal portal and add assertion checks there
    };
}
