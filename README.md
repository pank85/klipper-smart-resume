# klipper-smart-resume

> **Eval-mode G-code fast-forward & zero-Z-home print recovery for Klipper.**

[![Klipper](https://img.shields.io/badge/Klipper-Compatible-brightgreen)](#prerequisites)
[![Python 3](https://img.shields.io/badge/Python-3.8%2B-blue)](#prerequisites)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Resume an interrupted Klipper print from the **exact mid-layer stop point** in one click — without homing Z, without crashing into your model, and without manually digging through `klippy.log` and G-code files.

---

## The Problem

If a Klipper print dies mid-print (USB serial drop, MCU timeout, host reboot, or power glitch), standard recovery is painful and error-prone:

1. **Homing Z (`G28`) destroys tall or wide prints.** The printhead or X-gantry descends toward `Z=0` and slams directly into the half-finished model.
2. **Whole-layer recovery leaves visible seams or gaps.** Guessing the layer from `variables.cfg` only tells you which layer *started*, not where the nozzle actually stopped mid-layer.
3. **Klipper's `sd_pos` at shutdown is ahead of physical motion.** When an MCU disconnects, Klipper keeps reading ahead into `upcoming_bytes` for ~5 seconds before timing out. Resuming from the final `sd_pos` skips several millimeters of wall.
4. **Slicing out the middle of a G-code drops critical modal state.** Part cooling fan (`M106`), acceleration/cruise limits (`SET_VELOCITY_LIMIT`, `M204`), pressure advance (`SET_PRESSURE_ADVANCE`), extrusion mode (`M82`/`M83`), `G92` offsets, Z-hop height, and active `EXCLUDE_OBJECT_START` blocks are all lost unless reconstructed from line 1.
5. **Moving a cooled nozzle snaps the part off the bed.** If the nozzle cooled onto the PLA, moving X/Y before softening the tip drags or detaches the print.

---

## The Solution

`klipper-smart-resume` introduces an **Eval Mode** (pure-software G-code fast-forward) combined with a **No-Z-Home** recovery sequence:

```mermaid
flowchart LR
    A["Print Interrupted<br/>(MCU timeout / shutdown)"] --> B["Auto-Detect Stop Point<br/>(klippy.log receive_seq / checkpoint / DB)"]
    B --> C["Eval Mode Pass<br/>(Line 1 → Stop Point, ~2s, 0 motion)"]
    C --> D["Reconstruct Full State<br/>(X/Y/Z/E, temps, fan, accel, PA, objects)"]
    D --> E["Safe Resume Sequence<br/>(Heat 170°C → SET_KINEMATIC_POSITION Z → Lift → G28 X Y)"]
    E --> F["Continue Printing<br/>(Exact mid-layer resume + original tail)"]
```

### How It Compares

| Capability | Manual G-code Edit | Layer-Only Resume | `klipper-smart-resume` |
|---|:---:|:---:|:---:|
| Resumes mid-layer (exact byte/line) | Manual | No | **Automatic** |
| Accounts for Klipper read-ahead (`receive_seq` + `buffer_time`) | Manual | No | **Automatic** |
| No Z-homing (`SET_KINEMATIC_POSITION` + `G28 X Y`) | Manual | Rare | **Default (`NO_Z_HOME=1`)** |
| Softens nozzle to 170°C before moving off part | Manual | Rare | **Automatic** |
| Reconstructs fan, accel, PA, `M82/M83`, `EXCLUDE_OBJECT` | Easy to miss | Partial | **Full eval pass** |
| Dry-run preview before touching the printer | No | No | **`SMART_RESUME_EVAL`** |
| Zero Klipper core patches required | Yes | Yes | **Yes** |

---

## What `SMART_RESUME_EVAL` Looks Like

Run `SMART_RESUME_EVAL` from Mainsail/Fluidd (or CLI) to inspect the exact detected stop point and evaluated state **without writing any files or moving the printer**:

```text
=== SMART_RESUME EVAL RESULT ===
Source     : All-christmas-ornaments_v1.1_PLA_1h59m.gcode
Detection  : file=moonraker job_history (klippy_shutdown), target=klippy.log shutdown sd_pos=2532822
Resume At  : Line 91475 / 282241 (byte 2532822)
Layer      : 229 | Feature: Outer wall
Position   : X=91.953  Y=102.324  Z=46.000 (layer_z=46.000)
Temps/Fan  : Bed=60C  Nozzle=200C  Fan=252/255
Extrusion  : M83 (relative) | Feedrate: F3600
Dynamics   : SET_VELOCITY_LIMIT ACCEL=1000 ACCEL_TO_DECEL=500 MINIMUM_CRUISE_RATIO=0.5
Active Obj : EXCLUDE_OBJECT_START NAME=BaubleB1_stl_A_id_0_copy_0
Dry-run complete. No files written, printer not moved.
```

---

## Prerequisites

- **Klipper** with [`gcode_shell_command`](https://github.com/dw-0/kiauh) extra installed (easily added via KIAUH).
- **`[force_move] enable_force_move: True`** (provided in [`config/recovery_force_move.cfg`](config/recovery_force_move.cfg)) so Klipper allows `SET_KINEMATIC_POSITION`.
- **Saved bed mesh profile** named `default` (`BED_MESH_PROFILE LOAD="default"`).
- **Python 3.8+** (standard library only — zero pip dependencies).

---

## Quick Installation

```bash
git clone https://github.com/pank85/klipper-smart-resume.git
cd klipper-smart-resume
chmod +x install.sh
./install.sh
```

Add these two lines to your `~/printer_data/config/printer.cfg`:

```ini
[include recovery_force_move.cfg]
[include smart_resume.cfg]
```

Then run `RESTART` in Klipper.

---

## Klipper Macros (Mainsail / Fluidd)

| Macro | Description |
|---|---|
| `SMART_RESUME_EVAL` | **Dry-run only.** Shows the detected file, stop line/byte, layer, `X/Y/Z`, temps, fan, dynamics, and active object in the console. Does not write files or move the printer. |
| `SMART_RESUME_BUILD` | Evaluates and generates `<name>_SMART_RESUME_L<layer>.gcode` without starting the print. |
| `SMART_RESUME` | **1-click recovery:** evaluates, builds the resume G-code, and immediately starts printing (`NO_Z_HOME=1` by default). |

### Optional Parameters

All three macros accept optional overrides:

| Parameter | Default | Description |
|---|---|---|
| `FILE` | auto | Override G-code filename (e.g. `FILE="model.gcode"`) |
| `LAYER` | auto | Resume at a specific layer number |
| `LINE` | auto | Resume at a specific 1-based G-code line number |
| `BYTE_POS` | auto | Resume at a specific byte offset |
| `NO_Z_HOME` | `1` | `1` = no Z homing (`SET_KINEMATIC_POSITION` + `G28 X Y`); `0` = full `G28` |
| `Z_OVERRIDE` | auto | Manually override the evaluated Z height (mm) |
| `Z_LIFT` | `15` | Safe Z lift clearance above the model before XY homing (mm) |

Examples:

```gcode
; 1. Inspect first (dry-run)
SMART_RESUME_EVAL

; 2. 1-click resume without Z homing
SMART_RESUME

; 3. Manual override (specific layer + custom Z)
SMART_RESUME FILE="part.gcode" LAYER=142 Z_OVERRIDE=28.4 NO_Z_HOME=1
```

---

## CLI Usage

```bash
# Dry-run eval (auto-detect stop point)
python3 ~/printer_data/config/scripts/smart_resume.py eval

# Build resume G-code without starting
python3 ~/printer_data/config/scripts/smart_resume.py build --file model.gcode --layer 120 --no-z-home 1
```

---

## Pre-Flight Safety Checklist

- **Check bed adhesion** if the bed cooled down (PLA on a cold PEI sheet can pop loose).
- **Remove any stray blob** stuck at the stop point once the nozzle lifts.
- **Watch the first few seconds** of resumed extrusion and apply a small Z baby-step (`±0.05 mm`) from Mainsail/Fluidd if needed.
- **Only use `NO_Z_HOME=0`** if Z physically slipped *and* you have verified that your `[safe_z_home]` point has full clearance from the print.

---

## License

MIT — see [LICENSE](LICENSE).
