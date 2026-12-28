{ config
, lib
, pkgs
, self
, ...
}:
with lib;
{
  options = with types; {
    mine.autoUpdate = {
      enable = mkOption {
        type = bool;
        default = false;
        description = "Enable scheduled unattended flake updates with rollback on error.";
      };
      schedule = mkOption {
        type = str;
        default = "*-*-* 02:00:00";
        description = "systemd timer schedule";
      };
      inputs = mkOption {
        type = listOf str;
        default = [ ];
        description = ''
          Flake input names to update (passed to `nix flake update <names>`).
          If empty, ALL inputs are updated.
        '';
      };
      healthChecks = mkOption {
        type = listOf str;
        default = [
          ''if [ "$(systemctl --failed --no-legend | wc -l)" -ne 0 ]; then systemctl --failed --no-legend >&2; exit 1; fi''
          "systemctl is-active --quiet sshd.service"
          "systemctl is-active --quiet network-online.target"
        ];
        description = ''
          Shell commands to run as part of the post-activation health
          check, each run via `bash -c "<command>"`. A non-zero exit from
          any command means the update has failed
          and gets rolled back.
        '';
      };
      lockFile = mkOption {
        type = str;
        default = "/run/lock/nix-maintenance.lock";
        description = ''
          Lock file shared with nix-gc so a garbage collection never runs
          concurrently with an update; whichever starts second blocks until
          the other is done.
        '';
      };
      maxJobs = mkOption {
        type = nullOr ints.positive;
        default = null;
        example = 1;
        description = ''
          Number of derivations built in parallel during the update
          (`--max-jobs`). If null, the nix setting (`nix.settings.max-jobs`) is used.
        '';
      };
      cores = mkOption {
        type = nullOr ints.unsigned;
        default = null;
        example = 1;
        description = ''
          Number of cores a single build may use during the update (`--cores`,
          0 means all). If null, the nix setting (`nix.settings.cores`) is used.
        '';
      };
      healthCheckDelaySeconds = mkOption {
        type = int;
        default = 10;
        description = ''
          Seconds to wait after activation before running health
          checks.
        '';
      };
    };
  };

  config =
    let
      cfg = config.mine.autoUpdate;

      lockFile = escapeShellArg cfg.lockFile;
      flock = getExe' pkgs.util-linux "flock";

      # build limits of the update, passed to both nixos-rebuild calls
      buildFlags = concatStringsSep " " (
        optionals (cfg.maxJobs != null) [ "--max-jobs" (toString cfg.maxJobs) ]
        ++ optionals (cfg.cores != null) [ "--cores" (toString cfg.cores) ]
      );

      autoUpdateScript = pkgs.writeShellApplication {
        name = "auto-update";
        runtimeInputs = [
          pkgs.nix
          pkgs.coreutils
          pkgs.util-linux
          pkgs.systemd
          pkgs.bash
        ];
        # Safe against concurrent manual deploys (nixos-rebuild doesn't take lockFile):
        # - build first, activate only if nobody is switching and the system is unchanged,
        # - roll back only what this run activated, and only while it is still active,
        # - promote the exact store path that passed the health check (no second build).
        text = ''
          HOSTNAME=${escapeShellArg config.networking.hostName}
          # switch-to-configuration holds this lock while it activates ("Could not acquire lock")
          SWITCH_LOCK=/run/nixos/switch-to-configuration.lock

          current() { readlink -f /run/current-system; }
          switch_in_progress() {
            [ -e "$SWITCH_LOCK" ] && ! flock -n "$SWITCH_LOCK" true
          }

          if switch_in_progress; then
            echo "[auto-update] another activation is in progress (manual deploy?) - skipping this run"
            exit 0
          fi

          OLDSYSTEM="$(current)"
          NEWSYSTEM=""
          ACTIVATED=0
          COMMITTED=0
          WORKDIR="$(mktemp -d -t auto-update.XXXXXXXXXX)"

          finish() {
            local status=$?
            if [ "$ACTIVATED" -eq 1 ] && [ "$COMMITTED" -ne 1 ]; then
              if [ "$(current)" = "$NEWSYSTEM" ]; then
                echo "[auto-update] update not committed - restoring old system: $OLDSYSTEM" >&2
                "$OLDSYSTEM/bin/switch-to-configuration" test || echo "[auto-update] rollback activation FAILED" >&2
              else
                echo "[auto-update] system changed by someone else ($(current)) - not rolling back" >&2
              fi
            fi
            rm -rf "$WORKDIR"
            exit "$status"
          }
          trap finish EXIT TERM INT

          echo "[auto-update] old system generation: $OLDSYSTEM"
          echo "[auto-update] staging flake copy in: $WORKDIR"

          cp -r --no-preserve=mode ${self} "$WORKDIR/flake"
          chmod -R u+w "$WORKDIR/flake"

          UPDATE_INPUTS=(${concatStringsSep " " (map escapeShellArg cfg.inputs)})
          if [ "''${#UPDATE_INPUTS[@]}" -eq 0 ]; then
            echo "[auto-update] updating ALL flake inputs"
          else
            echo "[auto-update] updating flake inputs: ''${UPDATE_INPUTS[*]}"
          fi
          nix flake update --flake "$WORKDIR/flake" "''${UPDATE_INPUTS[@]}"

          echo "[auto-update] building the new system"
          if ! NEWSYSTEM="$(nix build ${buildFlags} --no-link --print-out-paths \
              "$WORKDIR/flake#nixosConfigurations.\"$HOSTNAME\".config.system.build.toplevel")"; then
            echo "[auto-update] build FAILED - nothing was activated" >&2
            exit 1
          fi
          echo "[auto-update] new system: $NEWSYSTEM"

          if [ "$NEWSYSTEM" = "$OLDSYSTEM" ]; then
            echo "[auto-update] no changes - nothing to do"
            COMMITTED=1
            exit 0
          fi
          if switch_in_progress || [ "$(current)" != "$OLDSYSTEM" ]; then
            echo "[auto-update] system was changed during the build (manual deploy?) - not activating" >&2
            exit 0
          fi

          echo "[auto-update] activating (test)"
          ACTIVATED=1
          if ! "$NEWSYSTEM/bin/switch-to-configuration" test; then
            echo "[auto-update] activation FAILED - old system will be restored on exit" >&2
            exit 1
          fi

          echo "[auto-update] waiting ${toString cfg.healthCheckDelaySeconds}s for services to stabilize before health check"
          sleep ${toString cfg.healthCheckDelaySeconds}

          echo "[auto-update] running post-activation health checks"
          healthy=1
          # shellcheck disable=SC2016 # literal $(...) inside these single-quoted strings is intentional - each is re-evaluated later via `bash -c`
          HEALTH_CHECKS=(${concatStringsSep " " (map escapeShellArg cfg.healthChecks)})
          for check in "''${HEALTH_CHECKS[@]}"; do
            echo "[auto-update] running health check: $check"
            if ! bash -c "$check"; then
              echo "[auto-update] health check FAILED: $check" >&2
              healthy=0
            fi
          done

          if [ "$healthy" -ne 1 ]; then
            echo "[auto-update] health check failed - old system will be restored on exit" >&2
            exit 1
          fi

          if [ "$(current)" != "$NEWSYSTEM" ]; then
            echo "[auto-update] system was changed during the health check - not promoting" >&2
            ACTIVATED=0
            exit 0
          fi

          echo "[auto-update] health check passed - promoting new generation"
          nix-env --profile /nix/var/nix/profiles/system --set "$NEWSYSTEM"
          "$NEWSYSTEM/bin/switch-to-configuration" switch
          COMMITTED=1
          echo "[auto-update] done"
        '';
      };
    in
    mkIf cfg.enable {
      systemd.services.auto-update = {
        description = "Update flake inputs and test/switch the system, with automatic rollback";
        after = [ "network-online.target" ];
        wants = [ "network-online.target" ];
        restartIfChanged = false;
        stopIfChanged = false;
        serviceConfig = {
          Type = "oneshot";
          ExecStart = "${flock} ${lockFile} ${getExe autoUpdateScript}";
          TimeoutStartSec = "infinity";
          TimeoutStopSec = "infinity";
          PrivateTmp = true;
          RestrictRealtime = true;
          LockPersonality = true;
          RemoveIPC = true;
          UMask = "0077";
        };
      };

      systemd.services.nix-gc.script = mkIf config.nix.gc.automatic (mkForce
        "exec ${flock} ${lockFile} ${getExe' config.nix.package.out "nix-collect-garbage"} ${config.nix.gc.options}");

      systemd.timers.auto-update = {
        description = "Timer for auto-update";
        timerConfig = {
          OnCalendar = cfg.schedule;
          Persistent = true;
        };
        wantedBy = [ "timers.target" ];
      };
    };
}
