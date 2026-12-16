{ pkgs, ... }: {
  # Add some default packages to the system.
  environment.systemPackages = with pkgs; [
    nano
    git
    openssh
    openssl
    coreutils
    nftables
    unixtools.netstat
    kitty # for TERMINFO
    pciutils
    usbutils
    dix # `nh os switch --target-host` diffs
  ];
}
