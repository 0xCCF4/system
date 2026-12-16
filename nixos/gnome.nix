{ config
, lib
, noxa
, pkgs
, ...
}:
with lib;
{

  imports = [
    ./presets.nix
  ];

  options.mine.desktop.gnome = with types; {
    enable = mkOption {
      type = bool;
      default = config.mine.presets.isWorkstation;
      description = "Enable GNOME desktop environment.";
    };
  };

  config =
    let
      cfg = config.mine.desktop.gnome;
    in
    mkIf cfg.enable {
      services.displayManager.gdm.enable = mkDefault true;
      services.desktopManager.gnome.enable = mkDefault true;
      services.avahi.enable = false;
      services.gnome.gnome-remote-desktop.enable = false;
      services.gnome.gnome-user-share.enable = false;
      services.gnome.rygel.enable = false;
      services.dleyna.enable = false;
      services.gnome.localsearch.enable = false;
      services.gnome.tinysparql.enable = false;
      services.geoclue2.enable = false;
      services.gnome.gnome-initial-setup.enable = false;
      services.gnome.gnome-browser-connector.enable = false;
      services.orca.enable = false; # screen reader, needs speechd
      services.speechd.enable = false;
      services.gnome.gnome-online-accounts.enable = false;
      services.gnome.evolution-data-server.enable = mkForce false;

      services.gnome.core-apps.enable = mkOverride 900 false;
      environment.gnome.excludePackages = with pkgs; [
        baobab
        cheese
        eog
        epiphany
        gedit
        simple-scan
        totem
        yelp
        evince
        file-roller
        geary
        seahorse
        gnome-calculator
        gnome-calendar
        gnome-characters
        gnome-clocks
        gnome-contacts
        gnome-font-viewer
        gnome-logs
        gnome-maps
        gnome-music
        # removed upstream in nixpkgs 0e38b80: gnome-screenshot removed, gnome-shell has native screenshot support
        gnome-system-monitor
        gnome-weather
        gnome-disk-utility
        gnome-connections
        gnome-tour
        xterm
      ];
    };
}
