{ config, lib, ... }: with lib;
{
  config = {
    nix.gc = {
      automatic = mkDefault true;
      dates = "*-*-* 07:00:00";
      options = "--delete-older-than 7d";
    };
    nix.optimise = {
      automatic = mkDefault true;
      dates = [ "weekly" ];
    };
  };
}
