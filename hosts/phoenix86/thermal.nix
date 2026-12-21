# Thermal and power management for phoenix86 (Dell Inspiron 5402, Tiger Lake).
#
# The firmware enforces a 15 W long-term package power limit through
# intel-rapl-mmio, independently of the ACPI platform profile.
# That limit is intentionally left at its default.
{ pkgs, ... }:
{
  # Exposes /dev/cpu/*/msr for rdmsr in phoenix-telemetry.
  boot.kernelModules = [ "msr" ];

  systemd.services.phoenix-power = {
    description = "Set the ACPI platform profile to performance";
    wantedBy = [ "multi-user.target" ];
    after = [ "systemd-modules-load.service" ];
    path = with pkgs; [
      coreutils
      gnugrep
    ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    script = ''
      f=/sys/firmware/acpi/platform_profile

      # dell_pc may register the profile interface after this unit starts.
      for _ in $(seq 30); do
        if [ -w "$f" ]; then break; fi
        sleep 1
      done

      if grep -qw performance "$f"_choices 2>/dev/null; then
        echo performance > "$f"
      fi
      echo "platform_profile=$(cat "$f" 2>/dev/null || echo missing)"
    '';
  };

  # Logs package temperature, power, throttling, fan and GPU state every 5 s.
  # Usage: journalctl -u phoenix-telemetry -f
  systemd.services.phoenix-telemetry = {
    description = "Thermal, power and throttle telemetry";
    wantedBy = [ "multi-user.target" ];
    after = [ "systemd-modules-load.service" ];
    path = with pkgs; [
      coreutils
      gnugrep
      msr-tools
    ];
    serviceConfig = {
      Restart = "always";
      RestartSec = 10;
      Nice = 19;
    };
    script = ''
      rd_var() {
        local _v=""
        if [ -n "$2" ] && { IFS= read -r _v || [ -n "$_v" ]; } 2>/dev/null < "$2"; then
          printf -v "$1" '%s' "$_v"
        else
          printf -v "$1" 'NA'
        fi
      }
      num() { case "$1" in "" | *[!0-9]*) return 1 ;; *) return 0 ;; esac; }

      # The GPU, fan and thermal-zone nodes can appear after this unit starts,
      # so detection is retried on every iteration until each one is found.
      find_gpu() {
        for c in /sys/class/drm/card[0-9]; do
          if [ -e "$c/gt_act_freq_mhz" ]; then echo "$c"; return 0; fi
        done
        return 0
      }
      find_smm() {
        local _n=""
        for h in /sys/class/hwmon/hwmon*; do
          if [ -f "$h/name" ] && { IFS= read -r _n || [ -n "$_n" ]; } 2>/dev/null < "$h/name" && [ "$_n" = dell_smm ]; then
            echo "$h"
            return 0
          fi
        done
        return 0
      }
      find_pkg() {
        z=$(grep -lx x86_pkg_temp /sys/class/thermal/thermal_zone*/type 2>/dev/null | head -n1)
        if [ -n "$z" ]; then dirname "$z"; fi
        return 0
      }

      GPU=""
      SMM=""
      PKG=""
      RAPL=/sys/class/powercap/intel-rapl:0/energy_uj
      MMIO=/sys/class/powercap/intel-rapl-mmio:0/constraint_0_power_limit_uw
      THR=/sys/devices/system/cpu/cpu0/thermal_throttle/package_throttle_total_time_ms

      rd_var e0 "$RAPL"
      rd_var t0 "$THR"
      while true; do
        sleep 5
        [ -n "$GPU" ] || GPU=$(find_gpu)
        [ -n "$SMM" ] || SMM=$(find_smm)
        [ -n "$PKG" ] || PKG=$(find_pkg)

        rd_var e1 "$RAPL"
        rd_var t1 "$THR"

        if [ -n "$PKG" ]; then rd_var temp "$PKG/temp"; else temp=NA; fi
        if num "$temp"; then temp=$((temp / 1000)); fi

        # Average package power over the interval, in watts with one decimal.
        w=NA
        if num "$e0" && num "$e1" && [ "$e1" -ge "$e0" ]; then
          d=$(( (e1 - e0) / 500000 ))
          w="$((d / 10)).$((d % 10))"
        fi

        dthr=NA
        if num "$t0" && num "$t1"; then dthr=$((t1 - t0)); fi

        rd_var pl1 "$MMIO"
        if num "$pl1"; then pl1=$((pl1 / 1000000)); fi

        if [ -n "$SMM" ]; then
          rd_var fan_rpm "$SMM/fan1_input"
          rd_var pwm "$SMM/pwm1"
        else
          fan_rpm=NA
          pwm=NA
        fi

        if [ -n "$GPU" ]; then
          rd_var gpu_act "$GPU/gt_act_freq_mhz"
          rd_var gpu_req "$GPU/gt_cur_freq_mhz"
          rd_var gpu_thr "$GPU/gt/gt0/throttle_reason_status"
          rd_var pl4 "$GPU/gt/gt0/throttle_reason_pl4"
        else
          gpu_act=NA
          gpu_req=NA
          gpu_thr=NA
          pl4=NA
        fi

        rd_var profile /sys/firmware/acpi/platform_profile
        { IFS=' ' read -r load _ || [ -n "$load" ]; } 2>/dev/null < /proc/loadavg || load=NA

        echo "temp_c=$temp pkg_w=$w throttled_ms=$dthr" \
          "fan_rpm=$fan_rpm pwm=$pwm" \
          "gpu_act=$gpu_act gpu_req=$gpu_req" \
          "gpu_thr=$gpu_thr pl4=$pl4" \
          "msr64f=$(rdmsr -p 0 0x64F 2>/dev/null || echo NA) mmio_pl1_w=$pl1" \
          "profile=$profile load=$load"

        e0=$e1
        t0=$t1
      done
    '';
  };
}
