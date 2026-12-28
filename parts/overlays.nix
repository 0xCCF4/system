{ inputs, withSystem, ... }: {
  flake.overlays.default =
    final: prev:
    let
      system = prev.stdenv.hostPlatform.system;
    in
    (withSystem system ({ config, ... }: config.packages))
    // {
      timetrax = inputs.timetrax.packages.${system}.default;
      frostx = inputs.frostx.packages.${system}.default;
      vota = inputs.vota.packages.${system}.default;
      zrb = inputs.zrb.packages.${system}.default;

      # box bundles claude-code, which is unfree. It is built here and not in perSystem
      # so that this pkgs decides: a host admits claude-code through mine.unfree.allowList.
      box = final.callPackage ../pkgs/box { };

      # devenv builds cachix's Nix 2.35 fork on top of nixComponents_git, which
      # nixpkgs 08188e7 switched to libgit2 2.0.0. Nix 2.35 still calls the
      # removed git_status_foreach_ext/GIT_STATUS_OPT_*, so nix-fetchers fails
      # to compile. Give only devenv's scope the 1.x libgit2 back. Drop this
      # once devenv moves to a Nix that builds against libgit2 2.
      devenv = prev.devenv.override {
        nixVersions = prev.nixVersions // {
          nixComponents_git = prev.nixVersions.nixComponents_git.overrideScope (_: _: {
            libgit2 = final.libgit2;
          });
        };
      };

      # The v0.1.1 tag of npm-lockfile-fix still declares version 0.1.0 in
      # setup.py, and pythonMetadataCheckPhase rejects that mismatch. drawio
      # needs this package to build. nixpkgs master carries the same patch;
      # drop this override once the nixpkgs input includes it.
      npm-lockfile-fix = prev.npm-lockfile-fix.overrideAttrs (old: {
        postPatch = (old.postPatch or "") + ''
          substituteInPlace setup.py \
            --replace-fail 'version="0.1.0"' 'version="${old.version}"'
        '';
      });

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

      # ssl-client-cert-file and ssl-client-key-file, see home/rss.nix
      newsboat = prev.newsboat.overrideAttrs (old: {
        patches = (old.patches or [ ]) ++ [ ./patches/newsboat-client-cert.patch ];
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

      # nixpkgs 08188e7 ships flit-core 4.2.0. hid-parser's pyproject still
      # requires flit_core<4, so its wheel build stops with "Unmet dependen-
      # cies" and takes solaar (programs.solaar) down with it. The upper bound
      # is stale: flit 4 keeps the API. Remove the overlay once upstream fixes
      # hid-parser. The --replace-fail below breaks the build loudly until then.
      python3Packages = prev.python3Packages.overrideScope (_pyFinal: pyPrev: {
        hid-parser = pyPrev.hid-parser.overrideAttrs (old: {
          postPatch = (old.postPatch or "") + ''
            substituteInPlace pyproject.toml \
              --replace-fail "flit_core >=3.2,<4" "flit_core >=3.2"
          '';
        });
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
