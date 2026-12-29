{ lib
, self
, config
, ...
}:
with lib;
let
  vault = config.mine.vm.guests.vault;
  # lux's mailserver on its ULA (hosts/lux/mailserver.nix), Vaultwarden's submission target
  mailAddress = self.nixosConfigurations.lux.config.mine.guestUla.addresses.mailserver;
in
{
  config = {
    networking.firewall.interfaces = genAttrs ([ "cloud-admin" ] ++ config.mine.wanInterfaces) (_: {
      allowedTCPPorts = [ 80 443 ];
      allowedUDPPorts = [ 443 ];
    });

    networking.nftables.tables.arca-forward-traffic = {
      family = "inet";
      content = ''
        chain forward {
          type filter hook forward priority filter; policy drop;

          ct state invalid drop
          ct state established,related accept

          # vault -> lux's mailserver (submission) over cloud-admin
          iifname "${vault.tap}" oifname "cloud-admin" ip6 daddr ${mailAddress} tcp dport 465 accept

          # microVM <-> microVM (mine.vm.networks)
          ${config.mine.vm.forwardRules}
          ${config.mine.nat64.forwardRules}

          drop
        }
      '';
    };
  };
}
