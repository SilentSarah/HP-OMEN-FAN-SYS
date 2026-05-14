# HP OMEN Fan Control

A Python fan control daemon for the **HP OMEN 16-c0xxx** (AMD Ryzen 7 5800H + RX 6600M) on Linux.

## What it controls

| Fan | Method |
|---|---|
| **AMD GPU fan** (RX 6600M) | Full PWM control (0–255) via `amdgpu` hwmon — precise speed curve |
| **CPU fans** (fan1, fan2) | BIOS-auto / boost-mode toggle via `hp-wmi` `pwm1_enable` |

> **Note:** The `hp-wmi` Linux kernel driver does not expose per-RPM CPU fan speed control — this is a firmware limitation. The script toggles between BIOS auto mode and full-boost mode based on temperature thresholds.

---

## Quick Start

```bash
# 1. Check your hardware (no root needed)
python3 omen_fan_control.py --info

# 2. Run interactively with live dashboard
sudo python3 omen_fan_control.py --monitor

# 3. Run with a specific profile
sudo python3 omen_fan_control.py --profile performance --monitor

# 4. Restore BIOS auto control and exit
sudo python3 omen_fan_control.py --restore
```

---

## Installation (systemd service)

```bash
sudo bash install.sh --profile balanced
```

This will:
- Copy files to `/opt/omen-fan-control/`
- Install and start `omen-fan-control.service`
- Enable it to auto-start on boot

### Useful commands (after install)

```bash
# Use the 'omen-fan' alias
sudo omen-fan --monitor

# View live logs
journalctl -u omen-fan-control -f

# View service status
systemctl status omen-fan-control

# Switch profile (restart service with new profile)
sudo systemctl stop omen-fan-control
sudo omen-fan --profile silent --daemon

# Uninstall
sudo bash install.sh --uninstall
```

---

## Profiles

Edit `/etc/omen-fan-control/config.json` to customise any profile.

| Profile | CPU Boost at | GPU Fan Behaviour |
|---|---|---|
| `silent` | 88 °C | Low and gradual, prioritises quiet |
| `balanced` | 80 °C | Good balance of noise vs thermals (default) |
| `performance` | 70 °C | Aggressive early ramp-up, best for gaming |
| `custom` | configurable | Edit `config.json` freely |

### Fan curve format

```json
"gpu_fan_curve": [
  [temp_celsius, fan_percent],
  [0,  25],
  [55, 50],
  [75, 80],
  [95, 100]
]
```

Points are linearly interpolated. Temperature is GPU edge temp in °C.

---

## Hardware Info

Tested on **HP OMEN by HP Laptop 16-c0xxx**:

| Component | Details |
|---|---|
| CPU | AMD Ryzen 7 5800H |
| GPU | AMD RX 6600M (dGPU) + Radeon 680M (iGPU) |
| CPU temp sensor | `k10temp` → `/sys/class/hwmon/hwmon6/temp1_input` |
| CPU fans (read) | `hp-wmi` → `/sys/class/hwmon/hwmon7/fan1_input`, `fan2_input` |
| CPU fan boost | `hp-wmi` → `/sys/class/hwmon/hwmon7/pwm1_enable` |
| GPU fan PWM | `amdgpu` → `/sys/class/hwmon/hwmon4/pwm1` |
| GPU temp | `amdgpu` → `/sys/class/hwmon/hwmon4/temp1_input` |

> The hwmon numbers (`hwmon4`, `hwmon6`, `hwmon7`) are discovered dynamically — the script won't break if they change between reboots.

---

## Requirements

- Python 3.8+
- `psutil` — `pip install psutil`
- Root / sudo for writing to hwmon PWM nodes
- Kernel modules: `hp-wmi`, `k10temp`, `amdgpu` (loaded by default on this laptop)

---

## Troubleshooting

**"Permission denied writing to …"**
→ Run with `sudo`. Writing to `/sys/class/hwmon/*/pwm*` requires root.

**GPU fan shows 0 RPM**
→ The RX 6600M fan stops at low temps (passive cooling). This is normal.

**hwmon paths changed after reboot**
→ Not a problem — the script re-discovers all paths on every launch.

**CPU fans not responding**
→ Direct CPU fan speed control is not supported by `hp-wmi`. Only boost mode (all-off vs all-on) is toggled. This is a kernel driver limitation, not a script bug.
