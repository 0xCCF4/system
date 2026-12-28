{ config, lib, pkgs, ... }: with lib;
{
  config = {
    # nixpkgs 08188e7 switches the nix package to libgit2 2.0.0. Nix 2.35.6+1
    # does not compile against it. libgit2 2.0.0 removed git_status_list and
    # nix-fetchers still calls it. 2.36.1+1 builds and is in the binary cache.
    # Pin that until the default works again.
    nix.package = mkDefault pkgs.nixVersions.nix_2_36;

    nix.settings.experimental-features = [
      "nix-command"
      "flakes"
      "pipe-operators"
    ];

    systemd.services.nix-daemon.environment.NIX_CURL_FLAGS = "-A Nix/${config.nix.package.version}";

    users.mutableUsers = mkDefault false;

    system.stateVersion = mkDefault "25.11";
  };
}
