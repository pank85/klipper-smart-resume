# klipper-smart-resume

**Eval-Mode G-code Fast-Forward & Safe Print Recovery for Klipper** (with zero Z-homing by default).

When a Klipper print stalls or disconnects mid-print (USB serial drop, MCU timeout, power glitch), `klipper-smart-resume` evaluates the original G-code file in **pure software from line 1 up to the exact stop point** — without moving motors or heating anything — reconstructs the complete modal & kinematic state, and generates a safe resume G-code that continues right where the print stopped.

## Why Eval Mode?

Instead of guessing a whole layer or forcing a full `G28` (which can crash the printhead or X-gantry into a tall model), `smart_resume.py`:

1. **Auto-detects the exact stop point** (in priority order):
   - `klippy.log` shutdown / `Timeout with MCU` → finds the last `Stats` line where `receive_seq` was still advancing (the true MCU-consumed `sd_pos`, stepped back ~1s for `buffer_time` so no wall gap is left).
   - `power_loss_checkpoint.json` (if present).
   - `variables.cfg` (`current_layer`) + Moonraker `job_history`.
2. **Evaluates the G-code from byte 0 to the stop point (~1–3s, zero side effects):**
   - Exact `X, Y, Z, E, F` (supports `G90`/`G91`, `M82`/`M83`, `G92`, `G0`/`G1`/`G2`/`G3`, Z-hop awareness)
   - Active temperatures (`M140`/`M190`, `M104`/`M109`, `PRINT_START BED=... EXTRUDER=...`)
   - Cooling fan (`M106`/`M107`)
   - Dynamics (`SET_VELOCITY_LIMIT`, `M204`, `SET_PRESSURE_ADVANCE`, `M220`, `M221`)
   - Cancel-object state (`EXCLUDE_OBJECT_DEFINE`, active `EXCLUDE_OBJECT_START`)
3. **Resumes safely without homing Z (`NO_Z_HOME=1`, default):**
   - Heats bed + softens nozzle to `170°C` **before** moving so the nozzle detaches cleanly from the part.
   - Sets known Z with `SET_KINEMATIC_POSITION Z=<eval_z>` and lifts safely (`+15mm`).
   - Homes **X and Y only** (`G28 X Y`) and reloads `BED_MESH_PROFILE LOAD="default"`.
   - Moves to `(5, 5)` at safe Z, heats to full print temperature, primes/retracts, restores all evaluated modal state, travels to `(X, Y)`, descends to `Z`, and continues the original G-code to the end.

## Prerequisites

- Klipper with `gcode_shell_command` extra (installable via KIAUH).
- `[force_move] enable_force_move: True` (included in `config/recovery_force_move.cfg`).
- A saved bed mesh profile named `default` (`BED_MESH_PROFILE LOAD="default"`).

## Installation

```bash
git clone https://github.com/pank85/klipper-smart-resume.git
cd klipper-smart-resume
chmod +x install.sh
./install.sh
```

Then add to your `~/printer_data/config/printer.cfg`:

```ini
[include recovery_force_move.cfg]
[include smart_resume.cfg]
```

And run `RESTART` in Klipper.

## Klipper Macros (Mainsail / Fluidd)

| Macro | What it does |
|---|---|
| `SMART_RESUME_EVAL` | **Dry-run only.** Prints the auto-detected file, line/byte, layer, `X/Y/Z`, temps, fan, dynamics, and active object to the console without writing files or moving the printer. |
| `SMART_RESUME_BUILD` | Runs eval and writes `<name>_SMART_RESUME_L<layer>.gcode` without starting the print. |
| `SMART_RESUME` | 1-click eval, build, and start resumed print immediately (`NO_Z_HOME=1` by default). |

### Optional Parameters

All three macros accept optional overrides:

- `FILE="my_print.gcode"` — override auto-detected filename
- `LAYER=229` / `LINE=91475` / `BYTE_POS=2532822` — override stop point
- `NO_Z_HOME=1` (default, no Z homing) or `NO_Z_HOME=0` (full `G28` — only if probe point is clear!)
- `Z_OVERRIDE=46.0` — manually override evaluated Z height (mm)
- `Z_LIFT=15` — clearance lift above current Z (mm)

Example:

```gcode
SMART_RESUME_EVAL
SMART_RESUME NO_Z_HOME=1 Z_LIFT=15
```

## CLI Usage

```bash
# Dry-run eval (auto-detect)
python3 ~/printer_data/config/scripts/smart_resume.py eval

# Build resume G-code for a specific layer without starting
python3 ~/printer_data/config/scripts/smart_resume.py build --file model.gcode --layer 120 --no-z-home 1
```

## Safety Notes

- Verify the printed part is still firmly attached to the bed before resuming (PLA on a cooled PEI sheet can pop loose).
- Watch the first few seconds of resumed extrusion and use Z baby-stepping (`±0.05 mm`) if needed.
- Only use `NO_Z_HOME=0` if you have verified that your `[safe_z_home]` point has full clearance from the print.

## License

MIT — see [LICENSE](LICENSE).
