{ config
, lib
, ...
}:
with lib;
{
  config = {
    zramSwap = {
      enable = mkDefault true;
      algorithm = mkDefault "zstd";
      memoryPercent = mkDefault 50;
    };

    boot.kernel.sysctl."vm.swappiness" = mkIf (config.zramSwap.enable) (mkDefault 180);
    boot.kernel.sysctl."vm.page-cluster" = mkIf (config.zramSwap.enable) (mkDefault 0);

    # zram lives in RAM, so the kernel OOM killer can fire before swap looks full; it then
    # picks by oom_score and may take down systemd --user and the whole session.
    # systemd-oomd acts earlier, on memory pressure / swap usage, and kills only the
    # offending cgroup. NixOS enables oomd but monitors no slices by default.
    # Only user slices are candidates: system services are never killed by oomd.
    systemd.oomd = {
      enable = mkDefault true;
      enableRootSlice = mkDefault false;
      enableSystemSlice = mkDefault false;
      enableUserSlices = mkDefault true; # pressure-based (80% for 30s), e.g. a nix eval in a terminal
    };
    # Swap-based too, but limited to user.slice: at >90% system swap usage, kill the
    # user cgroup using the most swap (the kill zram filling up would otherwise cause).
    systemd.slices.user.sliceConfig.ManagedOOMSwap = mkIf config.systemd.oomd.enableUserSlices (mkDefault "kill");

    # Nix builds: move nix-daemon (and all builds it runs) out of system.slice into its own
    # slice that oomd watches, so a runaway build is killed instead of the session.
    # Kills nix-daemon.service as a whole; nix-daemon.socket restarts it on the next request.
    systemd.slices.nix-build = mkIf (config.systemd.oomd.enable && config.nix.enable) {
      description = "Nix daemon and builds";
      sliceConfig = {
        ManagedOOMMemoryPressure = mkDefault "kill";
        ManagedOOMMemoryPressureLimit = mkDefault "80%";
        ManagedOOMSwap = mkDefault "kill";
      };
    };
    systemd.services.nix-daemon.serviceConfig = mkIf (config.systemd.oomd.enable && config.nix.enable) {
      Slice = "nix-build.slice";
      # Builds get their own cgroup (nix-daemon.service/nix-build-uid-<uid>), so oomd kills
      # the offending build instead of the whole daemon. Nix manages that subtree itself.
      Delegate = "yes";
    };
    nix.settings = mkIf (config.systemd.oomd.enable && config.nix.enable) {
      use-cgroups = mkDefault true;
      # use-cgroups is still gated: without this the daemon refuses to start at all.
      experimental-features = mkIf config.nix.settings.use-cgroups [ "cgroups" ];
    };

    # ManagedOOM* unit settings are pushed to oomd by PID 1 on daemon-reload, but NixOS
    # doesn't restart oomd when /etc/systemd/oomd.conf (systemd.oomd.settings) changes.
    systemd.services.systemd-oomd.restartTriggers = mkIf config.systemd.oomd.enable [
      config.environment.etc."systemd/oomd.conf".source
    ];
  };
}
