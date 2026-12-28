{ ... }: {
  description = "MX";
  authorizedKeys = [ ];
  workKeys = [ "ssh-mldsa44-ed25519 AAAAE3NzaC1tbGRzYTQ0LWVkMjU1MTkAAAVArKgsUC5S5X0UlWO+UQcm+X9f3xgTvKadEJuQuT9uAttlOGnkqmMrJ7cWstWhe0P08qOj3GS2xKsVieuA9YbWMprsHLpM7EZ5f7Fj4Dvi+VTvFLrUcwLPzBgqgQ95/euMuwJj9spT44m969pDDkeTPdbaRTikcz7kWX/10j6IXHoyBsMEGGTE+yb5lIJcoORZLv9J/73PA3s+PJQdFZf2NETfyGlzFKNyFVPsfqXg5B6Uw6j1XT1irZHBQ0vGYBlbnf3MPZ77Ap8Z51GYt6W037kkcIvC2n+VVZbsZ43AaWAqwPB+iaGtuCRQJ3cO/qZwBhbA7FJe2zo0E++wPSqFbyM5IP6d/eKeED7+V96WhYiGM0xnZNqtE9WDR57CYp58rYGP4h0Gl4IBjU+66s+lXBEsa4oVK5DxAipi+msvKfUKhfuV3E3QRq7vaErditYElTsjwfrUdPmG86lC9E+lOLUyLZZPw81Si7X6t2DnciLaZuAj7kIQEPaM44zCPONzqBNrEgGqubkA2ZyEKzZ5VkCj2fLFYDGkgza3L12ZuPVlr1LaUV9HaMXt0Tr9zas8282zHQ8MvY03wK/KClAEj2ztZMjWJSo6oK8BG90gynN8PbWQu6eYRJJZ2Ys7XKdMAm1sQzJ+xWkZgd5cNBe6sywLauiEIvyyN0yPntTVzN92ItNb668ID/04Rdw+Uiro4ECzpCvIwyu4bYpMkiZ5diDn0boWFwT5KhMK4zoGTKrfAxKQA0TQg3aSQ0t1osXfYDmNb/j21V2/lI5ZAjwwbh6pcijZzGf2MnEUQSAzcdwL9K2Vh6wYAiLqxiG/fSKcK+MFV/2HJylU6Hca3hvAqnRww4rjszJjm0/czbLjKgS9opccK7/KualVzpZn8WEHnAcNBWA41MUgQEo0MY0+IhGf71US9f+48CTWobYkL5Eb3SZbu5gdLTapwQyFPFm9MOihHbeRW/ohPPgPq6oAH/2MBes3R4hEGsARqVl00hMCNFdz5nVpugoKtEkJ6HNF9DwN6s/kQWQtTzbozPTzW/bNxRC2LqDpVeWNnK/L7Vnc1xM4LSMksGihJ0oQx8L9/rzMak50LkQY08vWyyFi2/SUfPYbuZWkNu/VJhW565oi8Xz++/l6PV26n2lX2bh2G7MC6Zxr91/ggRbT2K80QTQ0L4WRbWjmczVF1KIcEbGiZGb8D9+bjxYv7lIsXSxO8Rha5JB3JkPRF7KbjeoRn3u1jT7nHtEU1EyINxtBCj//jWlKdzVYb7/uIfdZaIxXE60kDcp2ECZQepyOB672Yc98IumGCOP0pZ+D34r9CaPQUb43jz2oy2Bq6OFr+IO8mOjOGDjGv7zvc4/uRADj+36FmwiwHzRJxnB+7bYVeK1Nia5R18eViegEP11eLjp9cjM0/xmWs0sBE7o9b3hnWc6dQF2Cx6v1VupEEJVxhMvObz98KHp4ObpUoBY8//whv67HUmwUtSUh0PzRiKZvBUSvQN0qPLTaHOPhPCET03i/uPsXKe+qgmnyMk+uGop65C33zO7+iitSL+IysoR+dXrf86MoesG2D7Gx4i1wO0aC9e+gDrpGSgvOl5BSMSyHJtBVtvwqlbuegoMeZNgOdcjcDoFVs/pVT3P9oYFGQsCeHeT5pZ5r4GhVvEAC+3rSNOE0yVDtBd/WEoTha+KrDSRqD/MnTA2+ND+xJf+XjPmPkMnN8sr+JyVbB3AWyraI0ETWP4VPuwWU+0EvFkIiZiY/Q43FywQhskCP0uQpEOCGhbiyHnF9MFyM6aaw/mpl" ];
  hashedPassword = null;
  trustedNixKeys = [
    "solis:4Iw4Mvtjs0bP1GZzx8oODumKqwGy7BcvgXcCdDGqsXo="
    "ignis:YR9LguVjA+CbCEHtlqeNvS8mhO5tMoTf2Q8L9JysRtc="
  ];
  home =
    { lib
    , osConfig
    , inputs
    , ...
    }:
      with lib;
      {
        home.mine.traits.traits = mkIf (osConfig.mine.presets.isWorkstation) [
          "development"
          "office"
        ];

        home.mine.todoman = mkIf osConfig.mine.presets.isWorkstation {
          enable = true;
          url = "https://${inputs.self.nixosConfigurations.lux.config.mine.services.caddyProxy.routes.caldav.public.domain}/mx/";
          username = "mx";
          passwordCommand = [
            "cat"
            osConfig.age.secrets.${
            inputs.noxa.lib.secrets.computeIdentifier {
              module = "caldav";
              ident = "mx-todolist-caldav-password";
            }
            }.path
          ];
        };

        home.mine.vota = mkIf osConfig.mine.presets.isWorkstation {
          url = "https://${inputs.self.nixosConfigurations.lux.config.mine.services.caddyProxy.routes.vota.public.domain}/";
          tokenFile = osConfig.age.secrets.${
          inputs.noxa.lib.secrets.computeIdentifier {
            module = "vota";
            ident = "mx-admin-token";
          }
          }.path;
        };
        home.mine.rss = mkIf osConfig.mine.presets.isWorkstation {
          enable = mkDefault true;
          url = "https://${inputs.self.nixosConfigurations.lux.config.mine.services.caddyProxy.routes.feeds.wireguardNetworks."cloud-admin".hostname}/";
          tokenFile = osConfig.age.secrets.${
          inputs.noxa.lib.secrets.computeIdentifier {
            module = "miniflux";
            ident = "api-token";
            hosts = [ osConfig.networking.hostName "lux" ];
          }
          }.path;
        };
      };
  os =
    { pkgs
    , lib
    , config
    , ...
    }:
      with lib;
      {
        environment.systemPackages = with pkgs; [
          kitty
        ];
        mine.virtualization.virtUsers = [ "mx" ];

        noxa.secrets.def =
          optionals (config.mine.presets.isWorkstation || config.networking.hostName == "lux") [
            {
              ident = "mx-todolist-caldav-password";
              module = "caldav";
              global = true;
              generator.script = "alnum";
              owner = "mx";
            }
          ]
          # Shared with lux, where hosts/lux/vota.nix hands it to the server
          # as an Admin Token file.
          ++ optionals (config.mine.presets.isWorkstation || config.networking.hostName == "lux") [
            {
              ident = "mx-admin-token";
              module = "vota";
              global = true;
              generator.script = "vota-admin-token";
              owner = "mx";
            }
          ]
          # Miniflux API token, one per workstation, shared with lux, where
          # hosts/lux/miniflux.nix registers it as an API key of the admin user
          ++ optionals config.mine.presets.isWorkstation [
            {
              ident = "api-token";
              module = "miniflux";
              hosts = [ config.networking.hostName "lux" ];
              generator.script = "miniflux-api-token";
              owner = "mx";
            }
          ];

        # Miniflux API key format: 64 hex characters (32 random bytes), as Miniflux generates
        # them itself; also used by hosts/lux/miniflux.nix for the same secrets
        age.generators.miniflux-api-token = { pkgs, ... }: "${getExe pkgs.openssl} rand -hex 32";

        # Vota's Admin Token format: `vta_` + 43 base64url characters.
        age.generators.vota-admin-token = { pkgs, ... }:
          "printf 'vta_%s' \"$(${getExe pkgs.openssl} rand 32 | ${getExe' pkgs.coreutils "basenc"} --base64url | ${getExe' pkgs.coreutils "tr"} -d '=\\n')\"";
      };
}
