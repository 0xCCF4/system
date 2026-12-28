{ config
, lib
, pkgs
, noxa
, ...
}:
with lib;
let
  cfg = config.mine.wireguardLeakGuard;

  # interface -> the prefixes routed into it (the AllowedIPs of its peers), from
  # both backends noxa uses (networking.wireguard, networking.wg-quick)
  tunnelPrefixes = mapAttrs (_: filter (prefix: !elem prefix [ "0.0.0.0/0" "::/0" ]))
    (mapAttrs (_: iface: concatMap (peer: peer.allowedIPs) iface.peers) config.networking.wireguard.interfaces
      // mapAttrs (_: iface: concatMap (peer: peer.allowedIPs) iface.peers) config.networking.wg-quick.interfaces);

  # prefix -> the tunnels it may leave through; default routes aren't a split tunnel
  prefixTunnels = zipAttrsWith (_: tunnels: unique tunnels)
    (concatLists (mapAttrsToList (iface: prefixes: map (prefix: { ${prefix} = iface; }) prefixes) tunnelPrefixes));

  # one named set per prefix holding the interfaces it may use: the tunnels, plus a LAN
  # interface while it is connected to a trusted network (added at runtime, see dispatcher)
  setName = prefix: "allowed_" + replaceStrings [ "." ":" "/" ] [ "_" "_" "_" ] prefix;
  sets = concatStrings (mapAttrsToList
    (prefix: tunnels: ''
      set ${setName prefix} {
        type ifname;
        elements = { ${concatMapStringsSep ", " (t: ''"${t}"'') tunnels} }
      }
    '')
    prefixTunnels);

  family = prefix: if hasInfix ":" prefix then "ip6" else "ip";
  rule = prefix: _: ''
    ${family prefix} daddr ${prefix} oifname != @${setName prefix} limit rate 6/minute burst 5 packets log prefix "wg-leak-guard: " level warn
    ${family prefix} daddr ${prefix} oifname != @${setName prefix} drop
  '';
  rules = concatStrings (mapAttrsToList rule prefixTunnels);
  # ... and traffic from them may only arrive through it (spoofed tunnel addresses)
  inRule = prefix: _: ''
    ${family prefix} saddr ${prefix} iifname != @${setName prefix} limit rate 6/minute burst 5 packets log prefix "wg-leak-guard in: " level warn
    ${family prefix} saddr ${prefix} iifname != @${setName prefix} drop
  '';
  inRules = concatStrings (mapAttrsToList inRule prefixTunnels);

  # NetworkManager connection uuid -> the sets its interface may join while it is up:
  # exactly the prefixes named for it, never everything a tunnel carries
  trustedSets = mapAttrs (_: map setName) cfg.trustedConnections;
  unknownPrefixes = subtractLists (attrNames prefixTunnels) (unique (concatLists (attrValues cfg.trustedConnections)));
  invalidUuids = filter (uuid: builtins.match "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}" uuid == null)
    (attrNames cfg.trustedConnections);

  nft = getExe' pkgs.nftables "nft";
  table = "inet wireguard-leak-guard";
  # every set back to just its tunnels, in one transaction (the tunnels never lose a packet)
  tunnelsOnly = pkgs.writeText "wireguard-leak-guard-tunnels-only.nft" (concatStrings (mapAttrsToList
    (prefix: tunnels: ''
      flush set ${table} ${setName prefix}
      add element ${table} ${setName prefix} { ${concatMapStringsSep ", " (t: ''"${t}"'') tunnels} }
    '')
    prefixTunnels));
  # installed as basic, pre-up and pre-down script: pre-down only reaches pre-down.d, and
  # down arrives after the device is gone, so trust is also dropped before a connection
  # comes up and before it goes down
  dispatcher = pkgs.writeShellScript "wireguard-leak-guard-dispatcher" ''
    action="$2"
    case "$action" in pre-up|up|pre-down|down) ;; *) exit 0 ;; esac
    # $1 can be empty when the device has vanished (e.g. a USB adapter pulled)
    iface="''${1:-''${DEVICE_IP_IFACE:-$DEVICE_IFACE}}"
    if [ -z "$iface" ]; then
      # can't tell which interface lost its connection: drop all runtime trust (fails closed)
      ${nft} -f ${tunnelsOnly}
      exit 0
    fi
    # the tunnels are always in their sets; their own events change nothing
    case " ${concatStringsSep " " (attrNames tunnelPrefixes)} " in *" $iface "*) exit 0 ;; esac
    # never inherit trust from an earlier connection on this interface
    for set in ${concatStringsSep " " (map setName (attrNames prefixTunnels))}; do
      ${nft} delete element ${table} "$set" "{ \"$iface\" }" 2>/dev/null || true
    done
    [ "$action" = up ] || exit 0
    case "$CONNECTION_UUID" in
    ${concatStrings (mapAttrsToList (uuid: sets: ''
      ${uuid})
        ${concatMapStrings (set: ''
          ${nft} add element ${table} ${set} "{ \"$iface\" }"
          echo "wg-leak-guard: trusting $iface for ${set} (connection $CONNECTION_UUID)"
        '') sets}
        ;;
    '') trustedSets)}
    esac
  '';
in
{
  options.mine.wireguardLeakGuard = with types; {
    enable = mkOption {
      type = bool;
      # like the ULA guard: only hosts on untrusted networks (doesn't switch others to nftables)
      default = config.mine.wanInterfaces != [ ];
      defaultText = literalExpression "config.mine.wanInterfaces != [ ]";
      description = ''
        Traffic to the prefixes routed through a WireGuard tunnel (its peers' AllowedIPs) may
        only leave through that tunnel, and traffic from them may only arrive through it;
        anything else is logged and dropped. Against routes
        pushed by an untrusted network (DHCP option 121, "TunnelVision" CVE-2024-3661), an
        untrusted network claiming the prefix as on-link ("TunnelCrack" LocalNet), or a tunnel
        that is down while its routes are gone: the traffic is dropped instead of leaking in
        clear text. Applies to the host itself and to forwarded traffic.
      '';
    };

    trustedConnections = mkOption {
      # a normalized network per entry; still compared as a string with the tunnels'
      # AllowedIPs, so spell it as they do (the assertion below names a mismatch)
      type = attrsOf (listOf noxa.lib.net.types.ipNetwork);
      default = { };
      example = { "0b5a6c1e-…" = [ "192.168.1.0/24" ]; };
      description = ''
        NetworkManager connection uuid -> the guarded prefixes (exactly as they appear in a
        tunnel's AllowedIPs) its interface may reach directly while that connection is up,
        e.g. the home Wi-Fi that IS the network behind a tunnel. Only the listed prefixes are
        opened, nothing else the tunnel carries. Matched by profile uuid, so a network only
        qualifies by passing that profile's authentication, not by its SSID; with a WPA PSK,
        anyone who knows the key can run a network that passes. Trust is dropped before the
        connection comes up or goes down, when it is down, and on every reload of the table
        (fails closed: reconnect to restore it). It also covers forwarded traffic.
      '';
    };
  };

  # only on the option: the peers (via noxa) must not decide whether nftables is on
  config = mkIf cfg.enable {
    assertions = [
      {
        assertion = unknownPrefixes == [ ];
        message = "mine.wireguardLeakGuard.trustedConnections: ${toString unknownPrefixes} not routed through any WireGuard tunnel (guarded: ${toString (attrNames prefixTunnels)})";
      }
      {
        # the uuids become shell case patterns in the dispatcher: no globs, no breaking out
        assertion = invalidUuids == [ ];
        message = "mine.wireguardLeakGuard.trustedConnections: ${toString invalidUuids} is not a lowercase NetworkManager connection uuid";
      }
    ];

    networking.nftables.enable = true;
    networking.nftables.tables.wireguard-leak-guard = {
      family = "inet";
      content = ''
        ${sets}
        chain prerouting {
          type filter hook prerouting priority raw; policy accept;
          ${inRules}
        }

        chain output {
          type filter hook output priority filter - 1; policy accept;
          ${rules}
        }

        chain forward {
          type filter hook forward priority filter - 1; policy accept;
          ${rules}
        }
      '';
    };

    networking.networkmanager.dispatcherScripts = mkIf (trustedSets != { } && config.networking.networkmanager.enable)
      (map (type: { source = dispatcher; inherit type; }) [ "basic" "pre-up" "pre-down" ]);
  };
}
