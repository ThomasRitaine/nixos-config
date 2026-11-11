# Freeze recovery and mitigations for phoenix86 (Dell Inspiron 5402, i7-1165G7).
#
# Incident 2026-11-11: hard freeze while idle (load 0.1, 60 °C, 3.8 W), nothing
# logged, 1.5 h dead until the power button. The same silent freeze happened
# on 6.12.21, 6.12.48, 6.18.26, 6.18.39 and 6.18.60, so it is not one kernel.
#
# Three layers:
#   1. Recovery:   any future freeze reboots the box by itself.
#   2. Evidence:   lockups become panics, and panics are saved to EFI pstore,
#                  then archived to /var/lib/systemd/pstore at the next boot.
#   3. Mitigation: turn off the idle power states behind most silent Tiger Lake
#                  and NVMe freezes. Costs about 1-2 W at idle, fine on AC.
#
# Tested 2026-11-11:
#   - sysrq crash with panic=10       -> automatic reboot, ~42 s downtime, pstore saved
#   - sysrq crash with panic=300      -> intel_oc_wdt reset the board in < 1 min
#   - SIGSTOP on a WatchdogSec unit   -> "Watchdog timeout", unit failed
# Each test crash used about 14 KiB of EFI variable storage that the firmware
# did not reclaim on a warm reboot (60% -> 74%). Do not crash-test casually.
{ config, pkgs, ... }:
{
  boot.kernelParams = [
    # 1. Reboot 10 s after a kernel panic (was only in generation 147, never committed)
    "panic=10"

    # 2. Limit each pstore crash record to the last 8 KiB of the kernel log:
    #    still holds the panic message and backtrace, uses less EFI storage.
    "pstore.kmsg_bytes=8192"

    # 3. Mitigations. To find the real culprit later, remove one at a time
    #    and wait for a freeze (the watchdog makes that cheap now).
    "intel_idle.max_cstate=2" # drop C3_ACPI, the deepest package idle state
    "i915.enable_dc=0" # no display power states on the forced headless HDMI-A-1
    "nvme_core.default_ps_max_latency_us=0" # no low-power states on the KIOXIA BG4 behind VMD
  ];

  boot.kernel.sysctl = {
    # 2. Turn kernel lockups into panics: they reboot (panic=10) and leave a pstore record
    "kernel.panic_on_oops" = 1;
    "kernel.softlockup_panic" = 1;
    "kernel.hardlockup_panic" = 1; # the NMI watchdog is already enabled
    # hung_task_panic stays 0: the USB WD Elements (an SMR drive) can stall writes
    # for minutes under Garage load. The root NVMe is covered by phoenix-liveness.
  };

  # 1. Hardware watchdog: systemd pings /dev/watchdog0 (intel_oc_wdt) about
  #    every 30 s. If the kernel freezes, the pings stop and the board resets.
  #    Verified working on this machine. Fallback if that ever changes:
  #    WatchdogDevice = "/dev/watchdog1"; (iTCO_wdt)
  systemd.settings.Manager = {
    RuntimeWatchdogSec = "60s";
    RebootWatchdogSec = "5min"; # also covers a shutdown that hangs
  };

  # 1. Root-disk liveness: covers a dead NVMe while the kernel and PID 1 are
  #    still alive. In that case the hardware watchdog keeps being pinged and
  #    would never fire. Pings systemd only after a successful direct read of
  #    the raw device and a direct write through ext4. If both keep failing or
  #    hang for 5 min, systemd calls reboot(2) directly, which works even when
  #    the disk is gone.
  systemd.services.phoenix-liveness = {
    description = "Reboot phoenix86 if the root NVMe stops responding";
    wantedBy = [ "multi-user.target" ];
    after = [ "local-fs.target" ];
    path = [
      pkgs.coreutils
      pkgs.util-linux
      config.systemd.package
    ];
    startLimitIntervalSec = 0;
    unitConfig.FailureAction = "reboot-immediate";
    serviceConfig = {
      Type = "notify";
      NotifyAccess = "all";
      WatchdogSec = "5min"; # leaves room for fstrim, restic and nix-gc I/O peaks
      TimeoutStopSec = "30s";
      Restart = "no"; # a restart would hide the failure from FailureAction
      StateDirectory = "phoenix-liveness";
      OOMScoreAdjust = -1000;
      Nice = -10;
    };
    script = ''
      dev=$(findmnt -no SOURCE /)
      blocks=$(( $(blockdev --getsize64 "$dev") / 4096 ))
      hb=/var/lib/phoenix-liveness/heartbeat

      # Ready first, so a slow first check never fails the unit at start
      systemd-notify --ready --status="watching $dev"

      while true; do
        off=$(( (RANDOM * 32768 + RANDOM) % blocks ))
        if dd if="$dev" of=/dev/null bs=4096 count=1 skip="$off" iflag=direct status=none \
          && dd if=/dev/zero of="$hb" bs=4096 count=1 oflag=direct,dsync conv=notrunc status=none; then
          systemd-notify WATCHDOG=1
        fi
        sleep 30
      done
    '';
  };

  # 2. Daily check: the unit fails (and shows in `systemctl --failed`) if EFI
  #    variable storage goes above 85%. A full store can break booting or BIOS
  #    settings, and pstore writes crash records there.
  systemd.services.efivars-space-check = {
    description = "Warn if EFI variable storage is filling up";
    path = [ pkgs.coreutils ];
    serviceConfig.Type = "oneshot";
    script = ''
      used=$(df --output=pcent /sys/firmware/efi/efivars | tail -1 | tr -dc 0-9)
      echo "EFI variable store: ''${used}% used"
      if [ "$used" -ge 85 ]; then
        echo "<3>EFI variable store ''${used}% full, pstore records are not being reclaimed"
        exit 1
      fi
    '';
  };
  systemd.timers.efivars-space-check = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "daily";
      Persistent = true;
    };
  };

  # The last sleep target that was still linked
  systemd.targets.suspend-then-hibernate.enable = false;
}
