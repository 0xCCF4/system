{ config
, lib
, pkgs
, ...
}:
with lib;
let
  cfg = config.mine.lockdown;

  table = "lockdown";
  stateDir = "/var/lib/lockdown";

  portList = ports: concatMapStringsSep ", " toString ports;

  # Loaded at runtime by the CLI, never by nftables.service: the table is not
  # part of networking.nftables.tables. With flushRuleset = false a rebuild
  # does not touch it.
  #
  # Accept here means "not dropped by the lockdown". A drop in any table is
  # final, so the regular firewall still applies on top: SSH stays limited to
  # the trusted WireGuard interfaces (nixos/ssh.nix).
  #
  # The first two lines make the load atomic and idempotent: create the table
  # if missing, delete it, recreate it in the same transaction.
  #
  # total = true also drops SSH and WireGuard: only the console is left.
  mkRules = total: pkgs.writeText "lockdown${optionalString total "-total"}.nft" ''
    table inet ${table}
    delete table inet ${table}
    table inet ${table} {
      chain input {
        type filter hook input priority filter - 10; policy drop;

        iifname "lo" accept
        ct state invalid drop

        # Replies to connections this host opened (DNS, updates, WireGuard
        # handshakes it initiated) and their ICMP errors
        ct direction reply accept
        ct state related accept

        ${optionalString (!total && cfg.allowedTCPPorts != [ ]) ''
          tcp dport { ${portList cfg.allowedTCPPorts} } accept
        ''}
        ${optionalString (!total && cfg.allowedUDPPorts != [ ]) ''
          udp dport { ${portList cfg.allowedUDPPorts} } accept
        ''}

        # IPv6 neighbor discovery: without it IPv6 fails even with static
        # addresses (the gateway is unreachable)
        icmpv6 type { nd-neighbor-solicit, nd-neighbor-advert } accept
        ${optionalString cfg.allowRouterAdvertisements ''
          icmpv6 type nd-router-advert accept
        ''}
        ${optionalString cfg.allowDhcp ''
          # Keep DHCP leases working
          udp sport 67 udp dport 68 accept
          udp sport 547 udp dport 546 accept
        ''}
      }

      chain forward {
        type filter hook forward priority filter - 10; policy drop;
      }
    }
  '';

  rulesNormal = mkRules false;
  rulesTotal = mkRules true;

  cli = pkgs.writeShellApplication {
    name = "lockdown";
    runtimeInputs = with pkgs; [ nftables conntrack-tools coreutils gnused util-linux hostname ];
    text = ''
      STATE=${stateDir}/active

      usage() {
        cat <<EOF
      Usage: lockdown <command>

        on [--total] [-y] [reason...]  enable lockdown (persists across reboots)
        off [-y]                       disable lockdown
        status                         show the lockdown state
        show [--total]                 print the ruleset that "on" loads
        apply                          reload according to the saved state (used by systemd)

      Lockdown drops all incoming traffic except ${if cfg.allowedTCPPorts == [ ] then "" else "TCP ${portList cfg.allowedTCPPorts}, "}${if cfg.allowedUDPPorts == [ ] then "" else "UDP ${portList cfg.allowedUDPPorts}, "}
      replies to this host's own connections, loopback, IPv6 neighbor discovery and DHCP.
      Forwarding is dropped. Enabling it flushes connection tracking, so existing
      connections must pass the lockdown rules again (SSH sessions survive, WireGuard
      peers reconnect).

      --total also drops SSH and WireGuard: only the local console is left.
      EOF
      }

      need_root() {
        if [ "$(id -u)" -ne 0 ]; then
          echo "lockdown: must run as root" >&2
          exit 1
        fi
      }

      confirm() {
        # $1: prompt. Skipped with -y or without a terminal.
        if [ "$ASSUME_YES" = 1 ] || [ ! -t 0 ]; then
          return 0
        fi
        read -r -p "$1 [y/N] " answer
        case "$answer" in
          y | Y | yes | YES) return 0 ;;
          *) echo "aborted"; exit 1 ;;
        esac
      }

      confirm_total() {
        # Total lockdown cuts SSH: ask for the hostname, even with -y on a terminal.
        if [ -n "''${SSH_CONNECTION:-}" ]; then
          echo "WARNING: you are connected over SSH. Total lockdown cuts this session" >&2
          echo "and every other remote access. Only the local console will work." >&2
        fi
        if [ "$ASSUME_YES" = 1 ] || [ ! -t 0 ]; then
          return 0
        fi
        read -r -p "Type the hostname ($(hostname)) to enable TOTAL lockdown: " answer
        if [ "$answer" != "$(hostname)" ]; then
          echo "aborted"
          exit 1
        fi
      }

      loaded() {
        nft list table inet ${table} >/dev/null 2>&1
      }

      saved_mode() {
        sed -n 's/^mode=//p' "$STATE" 2>/dev/null | head -n1
      }

      load() {
        # $1: normal | total
        if [ "$1" = total ]; then
          nft -f ${rulesTotal}
        else
          nft -f ${rulesNormal}
        fi
      }

      unload() {
        if loaded; then
          nft delete table inet ${table}
        fi
      }

      flush_connections() {
        # Every existing connection must pass the lockdown rules again.
        conntrack -F >/dev/null 2>&1 || echo "lockdown: WARNING: flushing conntrack failed" >&2
      }

      ASSUME_YES=0
      MODE=normal
      cmd="''${1:-status}"
      [ $# -gt 0 ] && shift
      while [ $# -gt 0 ]; do
        case "$1" in
          -y) ASSUME_YES=1; shift ;;
          --total) MODE=total; shift ;;
          --) shift; break ;;
          *) break ;;
        esac
      done

      case "$cmd" in
        on)
          need_root
          if [ "$MODE" = total ]; then
            confirm_total
          else
            confirm "Enable LOCKDOWN on $(hostname)? All services except SSH become unreachable."
          fi
          load "$MODE"
          by="''${SUDO_USER:-$(id -un)}"
          reason="''${*:-no reason given}"
          install -d -m 0700 ${stateDir}
          printf 'mode=%s\nsince=%s\nby=%s\nreason=%s\n' "$MODE" "$(date -Is)" "$by" "$reason" >"$STATE"
          flush_connections
          logger -t lockdown -p auth.crit "lockdown ENABLED ($MODE) by $by: $reason"
          echo "lockdown: ENABLED ($MODE) on $(hostname)"
          ;;
        off)
          need_root
          confirm "Disable lockdown on $(hostname)?"
          rm -f "$STATE"
          unload
          logger -t lockdown -p auth.crit "lockdown DISABLED by ''${SUDO_USER:-$(id -un)}"
          echo "lockdown: disabled on $(hostname)"
          ;;
        apply)
          # No conntrack flush: a rebuild or nftables reload must not cut sessions.
          need_root
          if [ -e "$STATE" ]; then
            mode="$(saved_mode)"
            load "''${mode:-normal}"
            echo "lockdown: state is active (''${mode:-normal}), ruleset loaded"
          else
            unload
            echo "lockdown: state is inactive"
          fi
          ;;
        status)
          if [ -e "$STATE" ]; then
            echo "lockdown: ACTIVE"
            sed 's/^/  /' "$STATE"
          else
            echo "lockdown: inactive"
          fi
          if [ "$(id -u)" -eq 0 ]; then
            if loaded; then
              echo "ruleset: loaded"
            else
              echo "ruleset: not loaded"
            fi
            if [ -e "$STATE" ] && ! loaded; then
              echo "WARNING: state is active but the ruleset is not loaded, run: lockdown apply" >&2
              exit 2
            fi
            if [ ! -e "$STATE" ] && loaded; then
              echo "WARNING: ruleset is loaded but the state is inactive, run: lockdown apply" >&2
              exit 2
            fi
          else
            echo "(run as root to check the loaded ruleset)"
          fi
          ;;
        show)
          if [ "$MODE" = total ]; then
            cat ${rulesTotal}
          else
            cat ${rulesNormal}
          fi
          ;;
        -h | --help | help)
          usage
          ;;
        *)
          usage >&2
          exit 1
          ;;
      esac
    '';
  };
in
{
  options.mine.lockdown = with types; {
    enable = mkOption {
      type = bool;
      default = config.networking.nftables.enable;
      defaultText = literalExpression "config.networking.nftables.enable";
      description = ''
        Provide the `lockdown` CLI. `lockdown on` loads an nftables table
        that drops all incoming traffic except SSH and WireGuard, and all
        forwarded traffic. `lockdown on --total` also drops SSH and
        WireGuard. The state persists across reboots and rebuilds.
      '';
    };

    allowedTCPPorts = mkOption {
      type = listOf port;
      default = config.services.openssh.ports;
      defaultText = literalExpression "config.services.openssh.ports";
      description = ''
        TCP ports still accepted during a normal lockdown. The regular
        firewall still applies, so SSH stays limited to the WireGuard
        interfaces.
      '';
    };

    allowedUDPPorts = mkOption {
      type = listOf port;
      default = concatLists (mapAttrsToList
        (_: iface: optional (iface.advertise.server != null) iface.advertise.server.listenPort)
        config.noxa.wireguard.interfaces);
      defaultText = literalExpression "the listen ports of WireGuard networks this host serves";
      description = ''
        UDP ports still accepted during a normal lockdown. Hosts that are
        WireGuard clients need none: their own handshakes re-open the
        tunnel after the lockdown flushed connection tracking.
      '';
    };

    allowDhcp = mkOption {
      type = bool;
      default =
        let
          net = config.networking;
          networkdDhcp = any
            (n: !(elem (n.networkConfig.DHCP or null) [ null "no" false ]))
            (attrValues config.systemd.network.networks);
          interfaceDhcp = any (i: i.useDHCP == true) (attrValues net.interfaces);
        in
        net.networkmanager.enable || net.useDHCP || interfaceDhcp || networkdDhcp;
      defaultText = literalExpression "whether NetworkManager, networking.useDHCP or a networkd network uses DHCP";
      description = "Accept DHCPv4/DHCPv6 replies during lockdown, so leases can be renewed.";
    };

    allowRouterAdvertisements = mkOption {
      type = bool;
      default = cfg.allowDhcp || any
        (n: (n.networkConfig.IPv6AcceptRA or null) == true)
        (attrValues config.systemd.network.networks);
      defaultText = literalExpression "allowDhcp, or a networkd network with IPv6AcceptRA";
      description = "Accept IPv6 router advertisements (SLAAC, default route) during lockdown.";
    };
  };

  config = mkIf cfg.enable {
    assertions = [{
      assertion = config.networking.nftables.enable;
      message = "mine.lockdown requires networking.nftables.enable";
    }];

    environment.systemPackages = [ cli ];

    mine.persistence.directories = [ stateDir ];

    # Re-applies the saved state at boot, before the network comes up, and
    # whenever nftables restarts or reloads. Stopping it never lifts the
    # lockdown: only `lockdown off` does.
    systemd.services.lockdown = {
      description = "Re-apply the lockdown state";
      after = [ "nftables.service" ];
      partOf = [ "nftables.service" ];
      before = [ "network-pre.target" "shutdown.target" ];
      wants = [ "network-pre.target" ];
      conflicts = [ "shutdown.target" ];
      wantedBy = [ "multi-user.target" ];
      restartTriggers = [ rulesNormal rulesTotal ];
      unitConfig = {
        DefaultDependencies = false;
        RequiresMountsFor = [ stateDir ];
        ReloadPropagatedFrom = [ "nftables.service" ];
      };
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        StateDirectory = "lockdown";
        StateDirectoryMode = "0700";
        ExecStart = "${getExe cli} apply";
        ExecReload = "${getExe cli} apply";
      };
    };
  };
}
