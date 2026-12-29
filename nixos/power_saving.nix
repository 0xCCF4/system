{ lib
, config
, pkgs
, ...
}:
with lib;
# Power saving for machines that sit idle most of the time: deep idle states (idle), and
# asleep in a fixed window every night, woken by the RTC (suspend). Both off by default.
let
  cfg = config.mine.powerSaving;
  sus = cfg.suspend;
in
{
  options.mine.powerSaving = with types; {
    idle.enable = mkOption {
      type = bool;
      default = false;
      description = ''
        Deep idle states: the powersave CPU governor, `powertop --auto-tune` at boot (runtime
        PM of PCI and USB devices, SATA link power) and the most aggressive PCIe ASPM policy.
        For always-on boxes on mains power; laptops use mine.tlp instead.
      '';
    };

    suspend = {
      enable = mkOption {
        type = bool;
        default = false;
        description = ''
          Suspend to RAM every night at `sleepAt` and wake by the RTC alarm at `wakeAt`. The
          host and whatever it serves are unreachable in between. Overrides mine.noSuspend.
          A missed window (powered off at `sleepAt`, booted later) is skipped.
        '';
      };
      sleepAt = mkOption {
        type = strMatching "[0-2][0-9]:[0-5][0-9]";
        default = "01:00";
        description = "Local time (HH:MM) to suspend at.";
      };
      wakeAt = mkOption {
        type = strMatching "[0-2][0-9]:[0-5][0-9]";
        default = "08:00";
        description = "Local time (HH:MM) to wake at: the first `wakeAt` after `sleepAt`, the next day if it is earlier (22:00 to 09:00 crosses midnight).";
      };
      waitFor = mkOption {
        type = listOf str;
        default = optional (config.services.zrb.client.enable or false) "zrb-send-daily.service";
        defaultText = literalExpression ''optional config.services.zrb.client.enable "zrb-send-daily.service"'';
        example = [ "zrb-send-daily.service" "borgbackup-job-daily.service" ];
        description = "Units that, while active at `sleepAt`, delay the suspend (e.g. a backup still sending).";
      };
      maxWait = mkOption {
        type = ints.positive;
        default = 45 * 60;
        description = "Seconds to wait at most for `waitFor` before suspending anyway.";
      };
    };
  };

  config = mkMerge [
    (mkIf cfg.idle.enable {
      powerManagement.enable = true;
      powerManagement.cpuFreqGovernor = mkDefault "powersave";
      powerManagement.powertop.enable = true;
      boot.kernelParams = [ "pcie_aspm.policy=powersupersave" ];
    })

    (mkIf sus.enable {
      assertions = [{
        assertion = sus.sleepAt != sus.wakeAt;
        message = "mine.powerSaving.suspend: sleepAt and wakeAt are both ${sus.sleepAt}.";
      }];

      # servers never suspend by default (nixos/no-suspend.nix)
      mine.noSuspend = false;

      systemd.timers.scheduled-suspend = {
        description = "Suspend for the night";
        wantedBy = [ "timers.target" ];
        timerConfig.OnCalendar = "*-*-* ${sus.sleepAt}:00";
      };
      systemd.services.scheduled-suspend = {
        description = "Suspend until ${sus.wakeAt} (RTC wake)";
        path = [ pkgs.coreutils config.systemd.package ];
        serviceConfig.Type = "oneshot";
        script = ''
          ${optionalString (sus.waitFor != [ ]) ''
            deadline=$(( $(date +%s) + ${toString sus.maxWait} ))
            while systemctl is-active --quiet ${escapeShellArgs sus.waitFor}; do
              if [ "$(date +%s)" -ge "$deadline" ]; then
                echo "still active after ${toString sus.maxWait}s, suspending anyway"
                break
              fi
              echo "waiting for ${concatStringsSep ", " sus.waitFor}"
              sleep 30
            done
          ''}
          # this night's window: from the last sleepAt (yesterday's, when the wait above ran
          # past midnight) to the first wakeAt after it; date handles DST
          now=$(date +%s)
          start=$(date -d 'today ${sus.sleepAt}' +%s)
          if [ "$start" -gt "$now" ]; then start=$(date -d 'yesterday ${sus.sleepAt}' +%s); fi
          day=$(date -d "@$start" +%F)
          wake=$(date -d "$day ${sus.wakeAt}" +%s)
          if [ "$wake" -le "$start" ]; then
            wake=$(date -d "$(date -d "$day +1 day" +%F) ${sus.wakeAt}" +%s)
          fi
          if [ "$wake" -le "$now" ]; then
            echo "already past ${sus.wakeAt}, not suspending"
            exit 0
          fi
          # The RTC alarm through sysfs, the suspend through systemd (its sleep hooks). Not
          # rtcwake: it opens /dev/rtc0, which chronyd keeps open (rtcfile, RTC trimming), and
          # fails with EBUSY. sysfs takes the epoch time; an armed alarm must be cleared first.
          alarm=/sys/class/rtc/rtc0/wakealarm
          echo 0 > "$alarm"
          echo "$wake" > "$alarm"
          if [ "$(cat "$alarm")" != "$wake" ]; then
            echo "the RTC alarm did not take, not suspending" >&2
            exit 1
          fi
          echo "suspending until $(date -d "@$wake")"
          systemctl suspend
        '';
      };
    })
  ];
}
