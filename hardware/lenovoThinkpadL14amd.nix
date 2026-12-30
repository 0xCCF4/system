{ inputs
, pkgs
, lib
, config
, disko
, nixos-hardware
, modulesPath
, ...
}:
with lib;
{
  imports = [
    ./disks/disko-zfs.nix
    ./modules/efi.nix
    nixos-hardware.nixosModules.lenovo-thinkpad
    nixos-hardware.nixosModules.common-pc-ssd
    nixos-hardware.nixosModules.common-cpu-amd
    nixos-hardware.nixosModules.common-gpu-amd
  ];

  # ZFS configuration
  mine.boot.zfs-disks = [
    "/dev/disk/by-partlabel/disk-main-root"
  ];
  mine.boot.zfs-mount-folders = [
    "/"
    "/nix"
    "/var"
    "/persist"
  ];

  # Drivers
  programs.solaar.enable = true;
  boot.initrd.availableKernelModules = [
    "nvme"
    "xhci_pci"
    "thunderbolt"
    "usb_storage"
    "usbhid"
    "sd_mod"
  ];
  boot.swraid.enable = true;
  boot.swraid.mdadmConf = "PROGRAM /usr/bin/env true";
  boot.kernelParams = [
    "acpi_backlight=native" # backlight through thinkpad_acpi (as the L14 module of nixos-hardware set it)
    "efi=disable_early_pci_dma" # no device DMA during early boot, before the IOMMU is up
  ];
  boot.kernelModules = [
    "kvm-amd"
    "dm-snapshot"
  ];
  boot.blacklistedKernelModules = [ "tiny_power_button" ];
  hardware.enableRedistributableFirmware = mkDefault true;
  # linux-firmware 20261224 breaks the QCNFA765 (WCN6855 hw2.1) wifi: ath11k_pci fails to
  # probe, no interface. Take this card's amss.bin from 20261124 (first package wins), the
  # rest stays current. Drop once linux-firmware ships a working one.
  # https://github.com/CachyOS/CachyOS-PKGBUILDS/issues/2369
  hardware.firmware =
    let
      fetch = file: hash: pkgs.fetchurl {
        url = "https://gitlab.com/kernel-firmware/linux-firmware/-/raw/20261124/ath11k/WCN6855/hw2.0/${file}";
        inherit hash;
      };
      amss = fetch "amss.bin" "sha256-4Ssj3cS40tKhCmUaXW/c0A9g/K6ITSz12tF2JyEfzf0=";
      amssNfa765 = fetch "nfa765/amss.bin" "sha256-jLXmOHfHz9xQAqfSi8XX99IDaBg+b5OxLJd7/QNRx7c=";
    in
    mkBefore [
      (pkgs.runCommand "ath11k-wcn6855-firmware-20261124" { } ''
        for hw in hw2.0 hw2.1; do
          dir=$out/lib/firmware/ath11k/WCN6855/$hw
          install -Dm444 ${amss} $dir/amss.bin
          install -Dm444 ${amssNfa765} $dir/nfa765/amss.bin
        done
      '')
    ];
  hardware.cpu.amd.updateMicrocode = mkDefault true;
  hardware.graphics.enable = true;
  hardware.graphics.enable32Bit = true;
  hardware.graphics.extraPackages = [ pkgs.mesa ];
  services.lvm.enable = true;
  services.fprintd.enable = true;
  services.xserver.videoDrivers = [ "amdgpu" ];
  hardware.bluetooth.enable = true;
  hardware.bluetooth.powerOnBoot = false; # radio off until switched on (remote Bluetooth bugs), TLP blocks it at startup too

  # System configuration
  nixpkgs.hostPlatform = mkDefault "x86_64-linux";
  networking.useDHCP = mkDefault true;
  powerManagement.cpuFreqGovernor = mkDefault "powersave";
  networking.networkmanager.enable = true;

  boot.binfmt.registrations.appimage = {
    wrapInterpreterInShell = false;
    interpreter = getExe pkgs.appimage-run;
    recognitionType = "magic";
    offset = 0;
    mask = ''\xff\xff\xff\xff\x00\x00\x00\x00\xff\xff\xff'';
    magicOrExtension = ''\x7fELF....AI\x02'';
  };

  boot.binfmt.emulatedSystems = [
    "aarch64-linux"
    "riscv64-linux"
  ];
  nix.settings.extra-platforms = [
    "aarch64-linux arm-linux"
    "riscv64-linux"
  ];
}
