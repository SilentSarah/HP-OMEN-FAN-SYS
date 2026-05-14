#!/usr/bin/env python3
"""
HP OMEN Fan Control Daemon
===========================
Supports: HP OMEN 16-c0xxx (AMD Ryzen 7 5800H + RX 6600M)

Fan control strategy:
  - Primary:  EC (Embedded Controller) registers via ec_sys module
              CPU fan → EC register 0x2C  (0–100 = speed %, 0xFF = auto)
              GPU fan → EC register 0x2D  (0–100 = speed %, 0xFF = auto)
  - Fallback: amdgpu hwmon PWM for GPU fan when EC is unavailable

Sensor reading:
  - CPU fan RPM → hwmon (hp-wmi) fan1_input
  - GPU fan RPM → hwmon (hp-wmi) fan2_input   ← correctly labelled
  - CPU temp    → hwmon (k10temp) temp1_input
  - GPU temp    → hwmon (amdgpu)  temp1_input (edge)

Usage (requires root for EC and hwmon writes):
  sudo python3 omen_fan_control.py [OPTIONS]

Options:
  --profile  <silent|balanced|performance|custom>  Set fan profile
  --monitor                                         Live monitoring dashboard
  --daemon                                          Run as background daemon
  --restore                                         Restore BIOS auto control and exit
  --config   <path>                                 Path to config.json
  --info                                            Print hardware info and exit
  --help                                            Show help

EC module setup (one-time, already done if ec_sys is loaded):
  sudo modprobe ec_sys write_support=1
"""

import os
import sys
import time
import json
import signal
import logging
import argparse
import glob
import struct
import psutil
from pathlib import Path
from datetime import datetime

# ─────────────────────────────────────────────────────────────────────────────
#  Constants
# ─────────────────────────────────────────────────────────────────────────────

HWMON_BASE   = "/sys/class/hwmon"
EC_IO_PATH   = "/sys/kernel/debug/ec/ec0/io"
LOG_FILE     = "/var/log/omen_fan_control.log"

# EC register offsets for HP OMEN 16-c0xxx
EC_CPU_FAN_REG = 0x2C   # Write 0–100 (speed %), 0xFF = BIOS auto
EC_GPU_FAN_REG = 0x2D   # Write 0–100 (speed %), 0xFF = BIOS auto
EC_AUTO_VALUE  = 0xFF   # Restore automatic control

# amdgpu hwmon PWM (fallback)
PWM_MAX    = 255
PWM_ENABLE_MANUAL = 1
PWM_ENABLE_AUTO   = 2


# ─────────────────────────────────────────────────────────────────────────────
#  Colour helpers
# ─────────────────────────────────────────────────────────────────────────────

def _is_tty() -> bool:
    return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()

class C:
    _on  = _is_tty()
    RST  = "\033[0m"        if _on else ""
    BOLD = "\033[1m"        if _on else ""
    RED  = "\033[91m"       if _on else ""
    YEL  = "\033[93m"       if _on else ""
    GRN  = "\033[92m"       if _on else ""
    CYN  = "\033[96m"       if _on else ""
    MAG  = "\033[95m"       if _on else ""
    BLU  = "\033[94m"       if _on else ""
    DIM  = "\033[2m"        if _on else ""
    CLR  = "\033[2J\033[H"  if _on else ""


# ─────────────────────────────────────────────────────────────────────────────
#  EC (Embedded Controller) interface
# ─────────────────────────────────────────────────────────────────────────────

class ECController:
    """
    Direct fan control via the ACPI EC through ec_sys debugfs.

    Registers (HP OMEN 16-c0xxx):
      0x2C – CPU fan speed  (0–100 = %, 0xFF = BIOS auto)
      0x2D – GPU fan speed  (0–100 = %, 0xFF = BIOS auto)

    Requires: modprobe ec_sys write_support=1
              Root access to /sys/kernel/debug/ec/ec0/io
    """

    def __init__(self, path: str = EC_IO_PATH):
        self.path      = path
        # Only use os.path.exists() here – os.access() on debugfs hangs without root.
        self.available = os.path.exists(self.path)

    def _check(self) -> bool:
        return self.available

    def _check_writable(self) -> bool:
        """Try a zero-byte write to see if we have write permission."""
        if not self.available:
            return False
        try:
            with open(self.path, "r+b"):
                pass
            return True
        except PermissionError:
            return False
        except Exception:
            return False

    def read_byte(self, offset: int) -> int | None:
        """Read a single EC register byte."""
        if not self.available:
            return None
        try:
            with open(self.path, "rb") as f:
                f.seek(offset)
                b = f.read(1)
            return b[0] if b else None
        except Exception as e:
            logging.warning("EC read at %#04x failed: %s", offset, e)
            return None

    def write_byte(self, offset: int, value: int) -> bool:
        """Write a single byte to an EC register."""
        if not self._check_writable():
            logging.warning("EC not writable at %s – is ec_sys loaded with write_support=1?", self.path)
            return False
        try:
            with open(self.path, "r+b") as f:
                f.seek(offset)
                f.write(bytes([value & 0xFF]))
            return True
        except PermissionError:
            logging.error("Permission denied writing EC at %#04x – run as root.", offset)
            return False
        except Exception as e:
            logging.error("EC write at %#04x failed: %s", offset, e)
            return False

    def set_cpu_fan(self, pct: float) -> bool:
        """Set CPU fan speed (0–100%). Clamps to valid range."""
        v = int(round(max(0.0, min(100.0, pct))))
        return self.write_byte(EC_CPU_FAN_REG, v)

    def set_gpu_fan(self, pct: float) -> bool:
        """Set GPU fan speed (0–100%). Clamps to valid range."""
        v = int(round(max(0.0, min(100.0, pct))))
        return self.write_byte(EC_GPU_FAN_REG, v)

    def restore_auto(self) -> bool:
        """Write 0xFF to both fan registers – hands control back to BIOS."""
        ok1 = self.write_byte(EC_CPU_FAN_REG, EC_AUTO_VALUE)
        ok2 = self.write_byte(EC_GPU_FAN_REG, EC_AUTO_VALUE)
        return ok1 and ok2

    def read_cpu_fan_ec(self) -> int | None:
        """Read current EC CPU fan register (0–100 = %, 0xFF = auto)."""
        return self.read_byte(EC_CPU_FAN_REG)

    def read_gpu_fan_ec(self) -> int | None:
        """Read current EC GPU fan register (0–100 = %, 0xFF = auto)."""
        return self.read_byte(EC_GPU_FAN_REG)

    def status_str(self) -> str:
        if not self.available:
            return "unavailable (modprobe ec_sys write_support=1)"
        if not self._check_writable():
            return "read-only (run as root for write access)"
        return f"available + writable ({self.path})"


# ─────────────────────────────────────────────────────────────────────────────
#  Hardware Monitor – sensor discovery & reading
# ─────────────────────────────────────────────────────────────────────────────

class HardwareMonitor:
    """
    Discovers and reads hardware sensors on the HP OMEN 16-c0xxx.

    hwmon7 (hp-wmi / hp-isa-0000):
      fan1_input → CPU fan RPM   (left / processor fan)
      fan2_input → GPU fan RPM   (right / graphics fan)
      pwm1_enable → BIOS fan mode toggle (2=auto, 0=boost)

    hwmon6 (k10temp):
      temp1_input → CPU Tctl temperature (millidegrees)

    hwmon4 (amdgpu – discrete RX 6600M):
      temp1_input → GPU edge temperature (millidegrees)
      pwm1        → GPU fan PWM 0–255 (fallback if EC unavailable)
      pwm1_enable → 1=manual, 2=auto
      fan1_input  → GPU fan RPM (redundant with hwmon7 fan2, cross-check)
    """

    def __init__(self):
        self.cpu_temp_path:   str | None = None
        self.gpu_temp_path:   str | None = None
        # GPU hwmon PWM (fallback)
        self.gpu_pwm_path:    str | None = None
        self.gpu_pwm_enable:  str | None = None
        # HP-WMI fan RPM paths – correctly labelled
        self.cpu_fan_rpm_path: str | None = None   # fan1_input
        self.gpu_fan_rpm_path: str | None = None   # fan2_input
        # HP-WMI boost toggle
        self.hp_pwm_enable:   str | None = None
        # Load monitoring
        self.gpu_busy_path:   str | None = None

    def discover(self) -> None:
        hwmons = sorted(glob.glob(f"{HWMON_BASE}/hwmon*"))
        if not hwmons:
            raise RuntimeError("No hwmon devices found.")

        for hwmon in hwmons:
            name_file = os.path.join(hwmon, "name")
            if not os.path.exists(name_file):
                continue
            name = _read_file(name_file).strip()

            # k10temp → CPU temperature
            if name == "k10temp" and self.cpu_temp_path is None:
                t = os.path.join(hwmon, "temp1_input")
                if os.path.exists(t):
                    self.cpu_temp_path = t

            # hp (hp-wmi) → CPU fan RPM (fan1) + GPU fan RPM (fan2) + boost
            elif name == "hp" and self.cpu_fan_rpm_path is None:
                f1 = os.path.join(hwmon, "fan1_input")
                f2 = os.path.join(hwmon, "fan2_input")
                pw = os.path.join(hwmon, "pwm1_enable")
                if os.path.exists(f1):
                    self.cpu_fan_rpm_path = f1
                if os.path.exists(f2):
                    self.gpu_fan_rpm_path = f2
                if os.path.exists(pw):
                    self.hp_pwm_enable = pw

            # amdgpu → find the dGPU with pwm1 write (RX 6600M)
            elif name == "amdgpu":
                pwm1    = os.path.join(hwmon, "pwm1")
                pwm1_en = os.path.join(hwmon, "pwm1_enable")
                temp1   = os.path.join(hwmon, "temp1_input")

                # Pick the amdgpu hwmon that has a PWM node (= dGPU)
                if os.path.exists(pwm1) and os.path.exists(pwm1_en) and self.gpu_pwm_path is None:
                    self.gpu_pwm_path   = pwm1
                    self.gpu_pwm_enable = pwm1_en
                    if os.path.exists(temp1) and self.gpu_temp_path is None:
                        self.gpu_temp_path = temp1
                    # New: GPU load (busy %)
                    busy = os.path.join(hwmon, "device", "gpu_busy_percent")
                    if os.path.exists(busy):
                        self.gpu_busy_path = busy

        self._validate()

    def _validate(self) -> None:
        missing = []
        if not self.cpu_temp_path:    missing.append("CPU temperature (k10temp)")
        if not self.cpu_fan_rpm_path: missing.append("CPU fan RPM (hp-wmi fan1)")
        if not self.gpu_fan_rpm_path: missing.append("GPU fan RPM (hp-wmi fan2)")
        if not self.gpu_pwm_path:     missing.append("GPU fan PWM (amdgpu) – fallback unavailable")
        if missing:
            logging.warning("Some sensors not found: %s", ", ".join(missing))

    # ── Readings ─────────────────────────────────────────────────────────────

    def read_cpu_temp(self) -> float | None:
        raw = _read_file_int(self.cpu_temp_path)
        return raw / 1000.0 if raw is not None else None

    def read_gpu_temp(self) -> float | None:
        raw = _read_file_int(self.gpu_temp_path)
        return raw / 1000.0 if raw is not None else None

    def read_cpu_fan_rpm(self) -> int | None:
        return _read_file_int(self.cpu_fan_rpm_path)

    def read_gpu_fan_rpm(self) -> int | None:
        return _read_file_int(self.gpu_fan_rpm_path)

    def read_gpu_pwm(self) -> int | None:
        return _read_file_int(self.gpu_pwm_path)

    # ── Load monitoring ───────────────────────────────────────────────────────

    def read_cpu_load(self) -> float:
        """Read system CPU usage (%). Non-blocking."""
        return psutil.cpu_percent(interval=None)

    def read_gpu_load(self) -> int | None:
        """Read GPU busy % from sysfs."""
        return _read_file_int(self.gpu_busy_path)

    # ── GPU fallback PWM write ────────────────────────────────────────────────

    def set_gpu_pwm_fallback(self, pct: float) -> bool:
        """Set GPU fan via amdgpu hwmon PWM. Only used if EC is unavailable."""
        value = int(round(max(0.0, min(100.0, pct)) / 100.0 * PWM_MAX))
        return (_write_file(self.gpu_pwm_enable, str(PWM_ENABLE_MANUAL)) and
                _write_file(self.gpu_pwm_path,   str(value)))

    def restore_gpu_pwm_auto(self) -> bool:
        return _write_file(self.gpu_pwm_enable, str(PWM_ENABLE_AUTO))

    def summary(self) -> str:
        lines = [
            f"  CPU temp path      : {self.cpu_temp_path}",
            f"  GPU temp path      : {self.gpu_temp_path}",
            f"  CPU fan RPM path   : {self.cpu_fan_rpm_path}  ← hp-wmi fan1",
            f"  GPU fan RPM path   : {self.gpu_fan_rpm_path}  ← hp-wmi fan2",
            f"  HP boost toggle    : {self.hp_pwm_enable}",
            f"  GPU PWM (fallback) : {self.gpu_pwm_path}",
            f"  GPU PWM enable     : {self.gpu_pwm_enable}",
        ]
        return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
#  Fan Curve
# ─────────────────────────────────────────────────────────────────────────────

def interpolate_fan_curve(temp: float, curve: list) -> float:
    """Linearly interpolate fan % from a [[temp, pct], …] curve."""
    if not curve:
        return 50.0
    if temp <= curve[0][0]:
        return float(curve[0][1])
    if temp >= curve[-1][0]:
        return float(curve[-1][1])
    for i in range(len(curve) - 1):
        t0, p0 = curve[i]
        t1, p1 = curve[i + 1]
        if t0 <= temp <= t1:
            return p0 + (temp - t0) / (t1 - t0) * (p1 - p0)
    return float(curve[-1][1])


def pct_to_pwm(pct: float) -> int:
    """Convert fan percentage (0-100) to amdgpu PWM value (0-255)."""
    return int(round(max(0.0, min(100.0, pct)) / 100.0 * PWM_MAX))


# ─────────────────────────────────────────────────────────────────────────────
#  Fan Controller
# ─────────────────────────────────────────────────────────────────────────────

class FanController:
    """
    Reads temps, applies fan curves, writes to EC or falls back to hwmon PWM.
    """

    def __init__(self,
                 hw: HardwareMonitor,
                 ec: ECController,
                 profiles: dict,
                 profile_name: str,
                 poll_interval: float = 2.0,
                 auto_profile_config: dict | None = None):
        self.hw               = hw
        self.ec               = ec
        self.profiles         = profiles
        self.profile_name     = profile_name
        self.poll_interval    = poll_interval
        self.auto_config      = auto_profile_config or {"enabled": False}
        self._running         = False
        self._last_switch_tic = 0
        self._is_boosted      = False  # True if shifted to performance via load

    def _compute(self) -> dict:
        cpu_temp  = self.hw.read_cpu_temp()
        gpu_temp  = self.hw.read_gpu_temp()
        cpu_rpm   = self.hw.read_cpu_fan_rpm()
        gpu_rpm   = self.hw.read_gpu_fan_rpm()
        ec_cpu    = self.ec.read_cpu_fan_ec()
        ec_gpu    = self.ec.read_gpu_fan_ec()
        cpu_load  = self.hw.read_cpu_load()
        gpu_load  = self.hw.read_gpu_load()

        # Handle auto-profiling
        if self.auto_config.get("enabled"):
            self._handle_auto_profile(cpu_load, gpu_load)

        profile = self.profiles.get(self.profile_name, {})
        cpu_curve     = profile.get("cpu_fan_curve", [[0,30],[100,100]])
        gpu_curve     = profile.get("gpu_fan_curve", [[0,30],[100,100]])

        cpu_pct = interpolate_fan_curve(cpu_temp or 0, cpu_curve)
        gpu_pct = interpolate_fan_curve(gpu_temp or 0, gpu_curve)

        return {
            "cpu_temp":  cpu_temp,
            "gpu_temp":  gpu_temp,
            "cpu_rpm":   cpu_rpm,
            "gpu_rpm":   gpu_rpm,
            "cpu_pct":   cpu_pct,
            "gpu_pct":   gpu_pct,
            "ec_cpu":    ec_cpu,
            "ec_gpu":    ec_gpu,
            "cpu_load":  cpu_load,
            "gpu_load":  gpu_load,
            "profile":   self.profile_name,
        }

    def _handle_auto_profile(self, cpu_load: float, gpu_load: int | None) -> None:
        """Switch to performance profile if load is high."""
        cpu_thresh = self.auto_config.get("cpu_load_threshold", 40)
        gpu_thresh = self.auto_config.get("gpu_load_threshold", 40)
        boost_prof = self.auto_config.get("switch_to_profile", "performance")
        delay      = self.auto_config.get("switch_back_delay", 30)

        # Check for high load
        is_loaded = (cpu_load >= cpu_thresh) or (gpu_load is not None and gpu_load >= gpu_thresh)

        if is_loaded:
            if not self._is_boosted and self.profile_name != boost_prof:
                logging.info("High load detected (CPU: %.1f%%, GPU: %s%%) – switching to %s profile",
                             cpu_load, gpu_load, boost_prof)
                self._original_profile = self.profile_name
                self.profile_name      = boost_prof
                self._is_boosted       = True
            self._last_switch_tic = time.time()
        else:
            # Drop back to original profile after delay
            if self._is_boosted and (time.time() - self._last_switch_tic > delay):
                logging.info("Load decreased – returning to %s profile", self._original_profile)
                self.profile_name = self._original_profile
                self._is_boosted  = False

    def _apply(self, state: dict) -> None:
        cpu_pct = state["cpu_pct"]
        gpu_pct = state["gpu_pct"]

        if self.ec.available and self.ec._check_writable():
            # Primary path: write directly to EC registers (controls both fans)
            self.ec.set_cpu_fan(cpu_pct)
            self.ec.set_gpu_fan(gpu_pct)
            logging.debug("EC control: CPU=%.0f%% GPU=%.0f%%", cpu_pct, gpu_pct)
        elif self.hw.gpu_pwm_path:
            # Fallback: GPU-only via amdgpu hwmon PWM
            # Note: CPU fan cannot be controlled in fallback mode (hwmon only reads EC)
            logging.debug("EC unavailable – GPU via amdgpu PWM: %.0f%%", gpu_pct)
            self.hw.set_gpu_pwm_fallback(gpu_pct)
        else:
            logging.warning("No fan control available – read-only mode")

    def tick(self) -> dict:
        state = self._compute()
        self._apply(state)
        return state

    def run(self) -> None:
        self._running = True
        logging.info("Fan control loop started (interval=%.1fs)", self.poll_interval)
        try:
            while self._running:
                state = self.tick()
                logging.debug(
                    "cpu=%.1f°C @%.0f%%  gpu=%.1f°C @%.0f%%  rpm(cpu=%s gpu=%s)",
                    state["cpu_temp"] or -1, state["cpu_pct"],
                    state["gpu_temp"] or -1, state["gpu_pct"],
                    state["cpu_rpm"], state["gpu_rpm"],
                )
                time.sleep(self.poll_interval)
        except KeyboardInterrupt:
            pass
        finally:
            self._restore()

    def _restore(self) -> None:
        logging.info("Restoring auto fan control…")
        if self.ec.available:
            self.ec.restore_auto()
        self.hw.restore_gpu_pwm_auto()
        logging.info("Done – fans returned to BIOS/driver auto control.")

    def stop(self) -> None:
        self._running = False


# ─────────────────────────────────────────────────────────────────────────────
#  Live Monitor (terminal dashboard)
# ─────────────────────────────────────────────────────────────────────────────

class Monitor:
    def __init__(self, controller: FanController, profile_name: str, ec: ECController):
        self.ctrl  = controller
        self.pname = profile_name
        self.ec    = ec

    def _temp_colour(self, temp: float | None, label: str) -> str:
        if temp is None: return f"{label}: {C.DIM}N/A{C.RST}"
        if temp >= 85:   colour = C.RED
        elif temp >= 70: colour = C.YEL
        else:            colour = C.GRN
        return f"{label}: {colour}{temp:.1f}°C{C.RST}"

    def _rpm_str(self, rpm: int | None, label: str) -> str:
        if rpm is None: return f"{label}: {C.DIM}N/A{C.RST}"
        colour = C.RED if rpm > 5000 else C.CYN
        return f"{label}: {colour}{rpm:,} RPM{C.RST}"

    def _bar(self, pct: float, width: int = 25) -> str:
        filled = int(round(pct / 100 * width))
        bar    = "█" * filled + "░" * (width - filled)
        if pct >= 85:   colour = C.RED
        elif pct >= 60: colour = C.YEL
        else:           colour = C.GRN
        return f"{colour}{bar}{C.RST} {pct:.0f}%"

    def _ec_mode_str(self, val: int | None) -> str:
        if val is None:         return f"{C.DIM}N/A{C.RST}"
        if val == EC_AUTO_VALUE: return f"{C.DIM}auto (0xFF){C.RST}"
        return f"{C.MAG}{val}%{C.RST}"

    def _load_str(self, load: float | int | None, label: str) -> str:
        if load is None: return f"{label}: {C.DIM}N/A{C.RST}"
        return f"{label}: {C.CYN}{load:.1f}%{C.RST}"

    def run(self) -> None:
        ec_mode = "EC" if (self.ec.available and self.ec._check_writable()) else "hwmon PWM (fallback)"
        print(f"\n{C.BOLD}{C.MAG}  🌀 HP OMEN Fan Control — {self.pname.upper()} profile{C.RST}")
        print(f"  Control mode: {C.CYN}{ec_mode}{C.RST}")
        print(f"  Press {C.BOLD}Ctrl+C{C.RST} to exit and restore auto fan control.\n")
        try:
            while True:
                state = self.ctrl.tick()
                now = datetime.now().strftime("%H:%M:%S")

                print(C.CLR, end="")
                print(f"\n{C.BOLD}{C.MAG}  🌀 HP OMEN Fan Control — {self.pname.upper()}  [{now}]{C.RST}")
                print(f"  Mode: {C.CYN}{ec_mode}{C.RST}\n")

                # Temperatures & Load
                print(f"  {C.BOLD}┌─ System Status ────────────────────────────────┐{C.RST}")
                print(f"  │  {self._temp_colour(state['cpu_temp'], 'CPU Temp '):<23} │ {self._load_str(state['cpu_load'], 'CPU Load'):<22} │")
                print(f"  │  {self._temp_colour(state['gpu_temp'], 'GPU Temp '):<23} │ {self._load_str(state['gpu_load'], 'GPU Load'):<22} │")

                # Fan speeds
                print(f"  {C.BOLD}├─ Fan Speeds (RPM) ─────────────────────────────┤{C.RST}")
                print(f"  │  {self._rpm_str(state['cpu_rpm'], 'CPU fan (fan1 / left )  '):<46}│")
                print(f"  │  {self._rpm_str(state['gpu_rpm'], 'GPU fan (fan2 / right)  '):<46}│")

                # Target fan curves
                print(f"  {C.BOLD}├─ Fan Target (from curve) ──────────────────────┤{C.RST}")
                print(f"  │  CPU target : {self._bar(state['cpu_pct'])}")
                print(f"  │  GPU target : {self._bar(state['gpu_pct'])}")

                # EC register values
                print(f"  {C.BOLD}├─ EC Registers ─────────────────────────────────┤{C.RST}")
                print(f"  │  CPU [0x2C] : {self._ec_mode_str(state['ec_cpu']):<30}")
                print(f"  │  GPU [0x2D] : {self._ec_mode_str(state['ec_gpu']):<30}")

                # Profile
                print(f"  {C.BOLD}├─ Status ───────────────────────────────────────┤{C.RST}")
                active_p = state.get("profile", self.pname)
                marker   = f" {C.YEL}(AUTO-BOOSTED){C.RST}" if active_p != self.pname else ""
                print(f"  │  Profile    : {C.MAG}{active_p}{C.RST}{marker}")
                print(f"  {C.BOLD}└───────────────────────────────────────────────────┘{C.RST}")

                time.sleep(self.ctrl.poll_interval)

        except KeyboardInterrupt:
            pass
        finally:
            print(f"\n  {C.YEL}Restoring auto fan control…{C.RST}")
            if self.ec.available:
                self.ec.restore_auto()
            self.ctrl.hw.restore_gpu_pwm_auto()
            print(f"  {C.GRN}Done. Fans returned to BIOS/driver auto control.{C.RST}\n")


# ─────────────────────────────────────────────────────────────────────────────
#  Utility helpers
# ─────────────────────────────────────────────────────────────────────────────

def _read_file(path: str) -> str:
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except Exception:
        return ""

def _read_file_int(path: str | None) -> int | None:
    if not path:
        return None
    raw = _read_file(path)
    try:
        return int(raw)
    except ValueError:
        return None

def _write_file(path: str | None, value: str) -> bool:
    if not path:
        return False
    try:
        with open(path, "w") as f:
            f.write(value + "\n")
        return True
    except PermissionError:
        logging.error("Permission denied writing to %s – run as root.", path)
        return False
    except Exception as e:
        logging.error("Error writing %s → %s: %s", value, path, e)
        return False


def check_root() -> None:
    if os.geteuid() != 0:
        print(f"{C.RED}Error:{C.RST} Fan control requires root privileges.")
        print(f" Re-run with: {C.BOLD}sudo python3 {sys.argv[0]}{C.RST}")
        sys.exit(1)


def try_load_ec_sys() -> bool:
    """Attempt to load ec_sys module with write support. Returns True if EC is available."""
    import subprocess

    # Check if already loaded and writable
    if os.path.exists(EC_IO_PATH):
        try:
            with open(EC_IO_PATH, "r+b"):
                return True
        except (PermissionError, OSError):
            pass

    # Try to load the module
    try:
        result = subprocess.run(
            ["modprobe", "ec_sys", "write_support=1"],
            capture_output=True,
            text=True,
            timeout=5
        )
        if result.returncode == 0:
            # Wait a moment for the module to initialize
            time.sleep(0.5)
            if os.path.exists(EC_IO_PATH):
                try:
                    with open(EC_IO_PATH, "r+b"):
                        logging.info("ec_sys module loaded successfully")
                        return True
                except (PermissionError, OSError):
                    pass
            logging.warning("ec_sys loaded but EC IO not accessible")
        else:
            logging.debug("modprobe ec_sys failed: %s", result.stderr)
    except Exception as e:
        logging.debug("Could not load ec_sys: %s", e)

    return False


def setup_logging(daemon: bool) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if daemon:
        try:
            fh = logging.FileHandler(LOG_FILE)
            fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
            handlers = [fh]
        except PermissionError:
            print(f"Warning: cannot write log to {LOG_FILE}, falling back to stdout.")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=handlers,
    )


def load_config(path: str) -> dict:
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        print(f"{C.YEL}Warning:{C.RST} Config not found at {path} – using built-in defaults.")
        return {}
    except json.JSONDecodeError as e:
        print(f"{C.RED}Error:{C.RST} Invalid JSON in config: {e}")
        sys.exit(1)


# ─────────────────────────────────────────────────────────────────────────────
#  Default profiles (fallback when config.json not found)
# ─────────────────────────────────────────────────────────────────────────────

DEFAULT_PROFILES = {
    "silent": {
        "cpu_fan_curve": [[0,20],[50,25],[65,35],[75,45],[85,60],[90,80],[95,100]],
        "gpu_fan_curve": [[0,20],[40,25],[55,35],[65,45],[75,60],[85,80],[95,100]],
    },
    "balanced": {
        "cpu_fan_curve": [[0,25],[50,35],[65,50],[75,65],[82,78],[88,90],[95,100]],
        "gpu_fan_curve": [[0,25],[40,35],[55,50],[65,65],[75,78],[85,90],[95,100]],
    },
    "performance": {
        "cpu_fan_curve": [[0,35],[45,50],[60,65],[70,80],[80,90],[88,100]],
        "gpu_fan_curve": [[0,35],[35,50],[50,65],[60,78],[70,90],[80,100]],
    },
}


# ─────────────────────────────────────────────────────────────────────────────
#  Entry point
# ─────────────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="HP OMEN 16-c0xxx Fan Control (AMD Ryzen 7 5800H + RX 6600M)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--profile", "-p",
                   choices=["silent", "balanced", "performance", "custom"],
                   default=None)
    p.add_argument("--monitor", "-m", action="store_true",
                   help="Live monitoring dashboard")
    p.add_argument("--daemon",  "-d", action="store_true",
                   help="Run as background daemon")
    p.add_argument("--restore", "-r", action="store_true",
                   help="Restore BIOS auto control and exit")
    # Prefer global /etc config, fallback to script directory (resolved)
    etc_config = Path("/etc/omen-fan-control/config.json")
    local_config = Path(__file__).resolve().parent / "config.json"
    default_config = str(etc_config) if etc_config.exists() else str(local_config)

    p.add_argument("--config",  "-c",
                   default=default_config)
    p.add_argument("--info",    "-i", action="store_true",
                   help="Print hardware info and exit (no root needed)")
    return p


def main() -> None:
    parser = build_parser()
    args   = parser.parse_args()

    # ── Info mode (no root) ───────────────────────────────────────────────────
    if args.info:
        hw = HardwareMonitor()
        hw.discover()
        # Try auto-load EC module if we have root
        if os.geteuid() == 0:
            try_load_ec_sys()
        ec = ECController()
        print(f"\n{C.BOLD}HP OMEN Hardware & Sensor Summary{C.RST}")
        print(hw.summary())
        print(f"\n  EC status          : {ec.status_str()}")
        print(f"\n{C.BOLD}Current Readings:{C.RST}")
        print(f"  CPU Temp   : {hw.read_cpu_temp()} °C")
        print(f"  GPU Temp   : {hw.read_gpu_temp()} °C")
        print(f"  CPU Fan    : {hw.read_cpu_fan_rpm()} RPM  ← hp-wmi fan1 (left)")
        print(f"  GPU Fan    : {hw.read_gpu_fan_rpm()} RPM  ← hp-wmi fan2 (right)")
        print(f"  GPU PWM    : {hw.read_gpu_pwm()} / 255  (amdgpu, fallback)")
        if ec.available:
            print(f"\n{C.BOLD}EC Registers:{C.RST}")
            cpu_ec = ec.read_cpu_fan_ec()
            gpu_ec = ec.read_gpu_fan_ec()
            print(f"  [0x2C] CPU fan : {cpu_ec:#04x} ({'auto' if cpu_ec == EC_AUTO_VALUE else f'{cpu_ec}%'})")
            print(f"  [0x2D] GPU fan : {gpu_ec:#04x} ({'auto' if gpu_ec == EC_AUTO_VALUE else f'{gpu_ec}%'})")
        print()
        return

    # ── All other modes need root ─────────────────────────────────────────────
    check_root()
    setup_logging(daemon=args.daemon)

    # Try to auto-load ec_sys module
    try_load_ec_sys()

    # ── Restore mode ──────────────────────────────────────────────────────────
    if args.restore:
        hw = HardwareMonitor()
        hw.discover()
        ec = ECController()
        print(f"{C.YEL}Restoring auto fan control…{C.RST}")
        if ec.available:
            ec.restore_auto()
            print(f"  EC registers written (0x2C=0xFF, 0x2D=0xFF)")
        hw.restore_gpu_pwm_auto()
        print(f"{C.GRN}Done.{C.RST}")
        return

    # ── Load config + profile ────────────────────────────────────────────────
    config       = load_config(args.config)
    profiles     = config.get("profiles", DEFAULT_PROFILES)
    poll         = config.get("poll_interval", 2.0)
    profile_name = args.profile or config.get("default_profile", "balanced")
    auto_config  = config.get("auto_profiling", {"enabled": False})

    if profile_name not in profiles:
        print(f"{C.RED}Error:{C.RST} Unknown profile '{profile_name}'. "
              f"Available: {', '.join(profiles.keys())}")
        sys.exit(1)

    # ── Hardware + EC setup ──────────────────────────────────────────────────
    hw = HardwareMonitor()
    hw.discover()
    ec = ECController()

    logging.info("Hardware:\n%s", hw.summary())
    logging.info("EC: %s", ec.status_str())
    logging.info("Profile: %s", profile_name)
    if auto_config.get("enabled"):
        logging.info("Auto-profiling: enabled (switch to %s if CPU > %s%% or GPU > %s%%)",
                     auto_config.get("switch_to_profile", "performance"),
                     auto_config.get("cpu_load_threshold", 40),
                     auto_config.get("gpu_load_threshold", 40))

    if not ec.available or not ec._check_writable():
        logging.warning("EC unavailable – will use amdgpu hwmon PWM as fallback for GPU fan only.")
        logging.warning("To enable EC: sudo modprobe ec_sys write_support=1")

    ctrl = FanController(hw, ec, profiles, profile_name, poll_interval=poll, auto_profile_config=auto_config)

    # ── Signals ───────────────────────────────────────────────────────────────
    def _on_signal(signum, frame):
        logging.info("Signal %d received – shutting down.", signum)
        ctrl.stop()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGHUP,  _on_signal)

    # ── Run ───────────────────────────────────────────────────────────────────
    if args.monitor:
        Monitor(ctrl, profile_name, ec).run()
    elif args.daemon:
        logging.info("Daemon started.")
        ctrl.run()
    else:
        logging.info("Fan control running (Ctrl+C to stop & restore auto).")
        ctrl.run()


if __name__ == "__main__":
    main()
