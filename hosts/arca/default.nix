{ lib
, self
, microvm
, noxa
, ...
}:
with lib;
let
  siblingModules = noxa.lib.nixDirectoryToAttr' ./.;
in
{
  imports = attrValues siblingModules
    ++ [
    ../../hardware/dellOptiplex3050Micro.nix

    microvm.nixosModules.host
  ]
    ++ self.lib.optionalsIfExist [
    ../../external/private/hosts/arca.nix
  ];

  config = {
    networking.hostName = "arca";
    mine.presets.primary = "server";
    networking.hostId = "087287a5";

    mine.admins = [ "mx" ];

    mine.boot.zfs-tpm-unlock = true;

    # SSH
    services.openssh = {
      enable = true;
      settings = {
        PermitRootLogin = "no";
        # TODO: temporary, set back to false
        PasswordAuthentication = true;
      };
    };

    mine.powerSaving.idle.enable = true;
    mine.powerSaving.suspend = {
      enable = true;
      sleepAt = "22:00";
      wakeAt = "09:00";
    };

    services.zrb.client.jobs.daily.onCalendar = "*-*-* 10:00:00";

    # TODO: temporary, remove once SSH over cloud-admin works
    mine.ssh.trustedInterfaces = [ "lan" ];

    # lux routes the microVMs' prefix back over cloud-admin (vault's submission to lux's
    # mailserver), without it lux's WireGuard drops their packets (AllowedIPs)
    mine.guestUla.advertiseOn = [ "cloud-admin" ];

    networking.networkmanager.enable = false;
    networking.useDHCP = false;
  };
}
