{ config
, pkgs
, lib
, mineSelf
, osConfig
, ...
}:
with lib;
{
  imports = [
    ./persistence.nix
  ];

  options.home.mine.element = with types; {
    enable = mkOption {
      type = bool;
      default = mineSelf.lib.evalMissingOption osConfig.mine.presets "isWorkstation" false;
      description = "Enable Element (Matrix client) desktop app";
    };

    settings = mkOption {
      default =
        let
          luxDomain = mineSelf.nixosConfigurations.lux.config.mine.info.domain;
        in
        {
          disable_custom_urls = false; # allow picking any homeserver at login; lux stays the default
          disable_guests = true;
        }
        // optionalAttrs (luxDomain != null) {
          default_server_config."m.homeserver" = {
            base_url = "https://${mineSelf.nixosConfigurations.lux.config.mine.services.matrix.domains.homeserver}";
            server_name = luxDomain;
          };
        };
      description = "Settings passed through to programs.element-desktop.settings, i.e. Element's config.json";
    };
  };

  config =
    let
      cfg = config.home.mine.element;
    in
    mkIf cfg.enable {
      programs.element-desktop = {
        enable = true;
        settings = cfg.settings;
        package = pkgs.element-desktop.override {
          commandLineArgs = "--password-store=gnome-libsecret";
        };
      };

      home.mine.persistence.data.directories = [
        ".config/Element"
      ];

      wayland.windowManager.hyprland.settings.permission = [
        {
          binary = "${getExe config.programs.element-desktop.package}";
          type = "screencopy";
          mode = "allow";
        }
      ];
    };
}
