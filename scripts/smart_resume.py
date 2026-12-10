#!/usr/bin/env python3
"""
smart_resume.py — G-code Eval-Mode Fast-Forward & Safe Print Recovery for Klipper.

Evaluates a G-code file from byte 0 up to the exact stop point (auto-detected from
klippy.log / power_loss_checkpoint.json / variables.cfg, or specified manually)
WITHOUT moving motors or heating anything, reconstructs the full modal/kinematic
state, and generates a safe resume G-code (default: NO Z-homing via
SET_KINEMATIC_POSITION + G28 X Y).
"""

import argparse
import ast
import configparser
import json
import os
import re
import socket
import sqlite3
import sys

PRINTER_DATA = os.path.expanduser("~/printer_data")
GCODES_DIR = os.path.join(PRINTER_DATA, "gcodes")
CONFIG_DIR = os.path.join(PRINTER_DATA, "config")
LOGS_DIR = os.path.join(PRINTER_DATA, "logs")
KLIPPY_LOG = os.path.join(LOGS_DIR, "klippy.log")
KLIPPY_SOCK = os.path.join(PRINTER_DATA, "comms", "klippy.sock")
CHECKPOINT_JSON = os.path.join(CONFIG_DIR, "power_loss_checkpoint.json")
VARS_CFG = os.path.join(CONFIG_DIR, "variables.cfg")
MOONRAKER_DB = os.path.join(PRINTER_DATA, "database", "moonraker-sql.db")

MAX_Z = 245.0

RE_NUM = r"(-?(?:\d+\.?\d*|\.\d+))"
RE_WORD = re.compile(r"\b([A-Za-z])" + RE_NUM)
RE_STATS_SD = re.compile(
    r"^Stats\s+([0-9.]+):.*?receive_seq=(\d+).*?sd_pos=(\d+)"
)
RE_LAYER_NUM = re.compile(r"BEFORE_LAYER_CHANGE\s+LAYER=(\d+)")
RE_Z_COMMENT = re.compile(r"^;Z:\s*" + RE_NUM)
RE_PRINT_START_BED = re.compile(r"\bBED=(\d+(?:\.\d+)?)")
RE_PRINT_START_EXT = re.compile(r"\bEXTRUDER=(\d+(?:\.\d+)?)")


def read_variables_cfg():
    out = {}
    if not os.path.exists(VARS_CFG):
        return out
    cp = configparser.ConfigParser()
    cp.read(VARS_CFG)
    if cp.has_section("Variables"):
        for k, v in cp.items("Variables"):
            try:
                out[k] = ast.literal_eval(v)
            except Exception:
                out[k] = v
    return out


def read_checkpoint_json():
    if not os.path.exists(CHECKPOINT_JSON):
        return None
    try:
        with open(CHECKPOINT_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("schema") == 1 and data.get("file"):
            return data
    except Exception:
        pass
    return None


def last_interrupted_job():
    """Return most recent non-resume job from Moonraker job_history."""
    if not os.path.exists(MOONRAKER_DB):
        return None
    try:
        con = sqlite3.connect(f"file:{MOONRAKER_DB}?mode=ro", uri=True)
        rows = con.execute(
            "SELECT filename, status, start_time, end_time FROM job_history "
            "ORDER BY start_time DESC LIMIT 10"
        ).fetchall()
        con.close()
        for fn, status, st, et in rows:
            if fn and "_SMART_RESUME_" not in fn and "_RESUME_" not in fn:
                return {"filename": fn, "status": status, "start_time": st, "end_time": et}
        if rows:
            fn, status, st, et = rows[0]
            return {"filename": fn, "status": status, "start_time": st, "end_time": et}
    except Exception:
        pass
    return None


def detect_shutdown_from_klippy_log():
    """
    Scan klippy.log for the most recent shutdown / MCU timeout event and find:
      - exact MCU-consumed sd_pos (last Stats line where receive_seq advanced)
      - shutdown reason
    """
    if not os.path.exists(KLIPPY_LOG):
        return None
    try:
        with open(KLIPPY_LOG, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return None

    shutdown_idx = None
    reason = None
    for i in range(len(lines) - 1, -1, -1):
        ln = lines[i]
        if "Transition to shutdown state:" in ln or "Timeout with MCU" in ln:
            shutdown_idx = i
            reason = ln.strip()
            break

    if shutdown_idx is None:
        return None

    stats_before = []
    start = max(0, shutdown_idx - 80)
    for i in range(start, shutdown_idx):
        m = RE_STATS_SD.match(lines[i])
        if m:
            stats_before.append((float(m.group(1)), int(m.group(2)), int(m.group(3))))

    if not stats_before:
        return None

    last_advancing_sd_pos = stats_before[0][2]
    prev_seq = stats_before[0][1]
    for ts, seq, sd_pos in stats_before[1:]:
        if seq > prev_seq:
            last_advancing_sd_pos = sd_pos
            prev_seq = seq
        else:
            break

    # Step back one Stats interval (~1s) to account for MCU buffer_time
    # so we never leave a gap in the printed wall.
    safe_sd_pos = last_advancing_sd_pos
    for idx in range(len(stats_before) - 1, 0, -1):
        if stats_before[idx][2] == last_advancing_sd_pos:
            safe_sd_pos = stats_before[idx - 1][2]
            break

    return {
        "sd_pos": safe_sd_pos,
        "last_advancing_sd_pos": last_advancing_sd_pos,
        "reason": reason,
    }


def resolve_gcode_path(filename):
    if not filename:
        return None
    if os.path.isabs(filename) and os.path.exists(filename):
        return filename
    cand = os.path.join(GCODES_DIR, filename)
    if os.path.exists(cand):
        return cand
    return None


def auto_detect_target(explicit_file=None, byte_pos=None, line_num=None, layer_num=None):
    """Resolve (gcode_path, mode, target_value, source_description)."""
    ckpt = read_checkpoint_json()
    job = last_interrupted_job()
    log_info = detect_shutdown_from_klippy_log()
    vars_cfg = read_variables_cfg()

    gcode_path = resolve_gcode_path(explicit_file)
    file_src = "explicit"
    if not gcode_path and ckpt:
        gcode_path = resolve_gcode_path(ckpt.get("file"))
        file_src = "power_loss_checkpoint.json"
    if not gcode_path and job:
        gcode_path = resolve_gcode_path(job.get("filename"))
        file_src = f"moonraker job_history ({job.get('status')})"
    if not gcode_path:
        raise RuntimeError("Could not auto-detect G-code file. Pass FILE=<name.gcode>.")

    if byte_pos is not None:
        return gcode_path, "byte", int(byte_pos), f"file={file_src}, target=explicit byte {byte_pos}"
    if line_num is not None:
        return gcode_path, "line", int(line_num), f"file={file_src}, target=explicit line {line_num}"
    if layer_num is not None:
        return gcode_path, "layer", int(layer_num), f"file={file_src}, target=explicit layer {layer_num}"

    if log_info and log_info.get("sd_pos"):
        return (
            gcode_path,
            "byte",
            log_info["sd_pos"],
            f"file={file_src}, target=klippy.log shutdown sd_pos={log_info['sd_pos']} ({log_info['reason']})",
        )
    if ckpt and ckpt.get("layer") is not None:
        return (
            gcode_path,
            "layer",
            int(ckpt["layer"]),
            f"file={file_src}, target=power_loss_checkpoint.json layer={ckpt['layer']}",
        )
    if "current_layer" in vars_cfg:
        return (
            gcode_path,
            "layer",
            int(vars_cfg["current_layer"]),
            f"file={file_src}, target=variables.cfg current_layer={vars_cfg['current_layer']}",
        )

    raise RuntimeError("Could not auto-detect stop position. Pass BYTE_POS=, LINE=, or LAYER=.")


def eval_gcode_to_target(gcode_path, mode, target):
    """
    Pure software evaluation of the G-code from byte 0 up to the target stop point.
    Tracks complete modal & kinematic state with ZERO physical printer side effects.
    """
    state = {
        "x": 0.0,
        "y": 0.0,
        "z": 0.0,
        "e": 0.0,
        "f": 3600.0,
        "layer_z": 0.0,
        "abs_xyz": True,
        "abs_e": False,  # OrcaSlicer / Klipper default M83
        "bed_temp": 60.0,
        "ext_temp": 200.0,
        "fan_speed": 0,
        "velocity_limit_cmd": None,
        "m204_cmd": None,
        "speed_factor": None,
        "flow_factor": None,
        "pressure_advance_cmd": None,
        "exclude_defines": [],
        "active_object": None,
        "layer": 0,
        "feature_type": None,
        "exec_block_line": None,
        "resume_line": None,
        "resume_byte": None,
    }

    with open(gcode_path, "rb") as f:
        raw_lines = f.readlines()

    byte_offset = 0
    stop_line_idx = None

    for idx, raw in enumerate(raw_lines):
        line_no = idx + 1
        line_len = len(raw)
        text = raw.decode("utf-8", errors="replace").strip()

        if mode == "byte" and byte_offset >= target:
            stop_line_idx = idx
            break
        if mode == "line" and line_no >= target:
            stop_line_idx = idx
            break
        if mode == "layer":
            m_l = RE_LAYER_NUM.search(text)
            if m_l and int(m_l.group(1)) == target:
                stop_line_idx = idx
                break

        if text.startswith("; EXECUTABLE_BLOCK_START"):
            state["exec_block_line"] = line_no

        if text.startswith(";"):
            m_zc = RE_Z_COMMENT.match(text)
            if m_zc:
                state["layer_z"] = float(m_zc.group(1))
            elif text.startswith(";TYPE:"):
                state["feature_type"] = text[6:].strip()
            byte_offset += line_len
            continue

        cmd = text.split(";", 1)[0].strip()
        if not cmd:
            byte_offset += line_len
            continue

        upper = cmd.upper()

        m_l = RE_LAYER_NUM.search(cmd)
        if m_l:
            state["layer"] = int(m_l.group(1))

        if upper.startswith("PRINT_START"):
            mb = RE_PRINT_START_BED.search(upper)
            me = RE_PRINT_START_EXT.search(upper)
            if mb:
                state["bed_temp"] = float(mb.group(1))
            if me:
                state["ext_temp"] = float(me.group(1))
            byte_offset += line_len
            continue

        if upper.startswith("EXCLUDE_OBJECT_DEFINE"):
            if cmd not in state["exclude_defines"]:
                state["exclude_defines"].append(cmd)
            byte_offset += line_len
            continue
        if upper.startswith("EXCLUDE_OBJECT_START"):
            state["active_object"] = cmd
            byte_offset += line_len
            continue
        if upper.startswith("EXCLUDE_OBJECT_END"):
            state["active_object"] = None
            byte_offset += line_len
            continue

        if upper.startswith("SET_VELOCITY_LIMIT"):
            state["velocity_limit_cmd"] = cmd
            byte_offset += line_len
            continue
        if upper.startswith("SET_PRESSURE_ADVANCE"):
            state["pressure_advance_cmd"] = cmd
            byte_offset += line_len
            continue

        tok = upper.split()[0]

        if tok in ("G0", "G1", "G2", "G3"):
            words = {k.upper(): float(v) for k, v in RE_WORD.findall(cmd)}
            if "F" in words:
                state["f"] = words["F"]
            if "X" in words:
                state["x"] = words["X"] if state["abs_xyz"] else state["x"] + words["X"]
            if "Y" in words:
                state["y"] = words["Y"] if state["abs_xyz"] else state["y"] + words["Y"]
            if "Z" in words:
                state["z"] = words["Z"] if state["abs_xyz"] else state["z"] + words["Z"]
            if "E" in words:
                e_val = words["E"]
                if state["abs_e"]:
                    if e_val > state["e"]:
                        state["layer_z"] = state["z"]
                    state["e"] = e_val
                else:
                    if e_val > 0:
                        state["layer_z"] = state["z"]
                    state["e"] += e_val
        elif tok == "G90":
            state["abs_xyz"] = True
        elif tok == "G91":
            state["abs_xyz"] = False
        elif tok == "M82":
            state["abs_e"] = True
        elif tok == "M83":
            state["abs_e"] = False
        elif tok == "G92":
            words = {k.upper(): float(v) for k, v in RE_WORD.findall(cmd)}
            if "X" in words:
                state["x"] = words["X"]
            if "Y" in words:
                state["y"] = words["Y"]
            if "Z" in words:
                state["z"] = words["Z"]
            if "E" in words:
                state["e"] = words["E"]
        elif tok in ("M140", "M190"):
            words = {k.upper(): float(v) for k, v in RE_WORD.findall(cmd)}
            if "S" in words and words["S"] > 0:
                state["bed_temp"] = words["S"]
        elif tok in ("M104", "M109"):
            words = {k.upper(): float(v) for k, v in RE_WORD.findall(cmd)}
            if "S" in words and words["S"] > 0:
                state["ext_temp"] = words["S"]
        elif tok == "M106":
            words = {k.upper(): float(v) for k, v in RE_WORD.findall(cmd)}
            if "S" in words:
                state["fan_speed"] = int(round(words["S"]))
        elif tok == "M107":
            state["fan_speed"] = 0
        elif tok == "M204":
            state["m204_cmd"] = cmd
        elif tok == "M220":
            words = {k.upper(): float(v) for k, v in RE_WORD.findall(cmd)}
            if "S" in words:
                state["speed_factor"] = words["S"]
        elif tok == "M221":
            words = {k.upper(): float(v) for k, v in RE_WORD.findall(cmd)}
            if "S" in words:
                state["flow_factor"] = words["S"]

        byte_offset += line_len

    if stop_line_idx is None:
        raise RuntimeError(f"Target ({mode}={target}) not found in {gcode_path}")

    state["resume_line"] = stop_line_idx + 1
    state["resume_byte"] = byte_offset
    state["total_lines"] = len(raw_lines)
    return state, raw_lines, stop_line_idx


def build_resume_gcode(
    gcode_path,
    state,
    raw_lines,
    stop_line_idx,
    no_z_home=True,
    z_lift=15.0,
    z_override=None,
):
    """Build the safe resume G-code file from the evaluated state."""
    known_z = float(z_override) if z_override is not None else float(state["z"])
    target_z = float(z_override) if z_override is not None else float(state["z"])
    safe_z = min(MAX_Z, max(known_z, state["layer_z"]) + float(z_lift))

    bed = int(round(state["bed_temp"]))
    ext = int(round(state["ext_temp"]))
    soften_temp = min(170, ext)
    fan = int(state["fan_speed"])

    header_end = state["exec_block_line"] or 0
    header_bytes = b"".join(raw_lines[:header_end])

    homing_desc = "NO_Z_HOME (SET_KINEMATIC_POSITION + G28 X Y)" if no_z_home else "FULL G28"
    resume_lines = [
        "",
        "; === SMART_RESUME (EVAL MODE) ===",
        f"; Source: {os.path.basename(gcode_path)}",
        f"; Layer: {state['layer']} | Resume Line: {state['resume_line']} | Byte: {state['resume_byte']}",
        f"; Evaluated Pos: X={state['x']:.3f} Y={state['y']:.3f} Z={known_z:.3f} (layer_z={state['layer_z']:.3f})",
        f"; Homing: {homing_desc}",
        "",
    ]

    for edef in state["exclude_defines"]:
        resume_lines.append(edef)

    resume_lines += [
        "G90",
        "G21",
        "M83",
        "",
        "; 1. Heat bed & soften nozzle BEFORE moving so nozzle detaches cleanly",
        f"M140 S{bed}",
        f"M104 S{soften_temp}",
        f"M190 S{bed}",
        f"M109 S{soften_temp}",
        "",
    ]

    if no_z_home:
        resume_lines += [
            "; 2. Set known Z height WITHOUT homing Z, then lift safely above print",
            f"SET_KINEMATIC_POSITION Z={known_z:.3f}",
            f"G1 Z{safe_z:.3f} F600",
            "",
            "; 3. Home X and Y ONLY (never lowers Z near the model)",
            "G28 X Y",
            "",
            "; 4. Load bed mesh",
            'BED_MESH_PROFILE LOAD="default"',
            "",
        ]
    else:
        resume_lines += [
            "; 2. Full G28 (ensure safe_z_home point is clear!)",
            "BLTOUCH_DEBUG COMMAND=reset",
            "BLTOUCH_DEBUG COMMAND=pin_up",
            "G28",
            'BED_MESH_PROFILE LOAD="default"',
            f"G1 Z{safe_z:.3f} F600",
            "",
        ]

    resume_lines += [
        "; 5. Heat to full print temp at safe Z, prime & retract",
        "G1 X5 Y5 F6000",
        f"M109 S{ext}",
        "G92 E0",
        "G1 E4 F300",
        "G1 E-1.2 F2400",
        "",
        "; 6. Restore evaluated modal state",
        f"M106 S{fan}" if fan > 0 else "M107",
    ]

    if state["velocity_limit_cmd"]:
        resume_lines.append(state["velocity_limit_cmd"])
    else:
        resume_lines.append("SET_VELOCITY_LIMIT SQUARE_CORNER_VELOCITY=5")
    if state["m204_cmd"]:
        resume_lines.append(state["m204_cmd"])
    if state["pressure_advance_cmd"]:
        resume_lines.append(state["pressure_advance_cmd"])
    if state["speed_factor"] is not None:
        resume_lines.append(f"M220 S{state['speed_factor']:.1f}")
    if state["flow_factor"] is not None:
        resume_lines.append(f"M221 S{state['flow_factor']:.1f}")
    if state["active_object"]:
        resume_lines.append(state["active_object"])

    resume_lines += [
        "",
        "; 7. Move to evaluated XY at safe Z, descend to Z, un-retract & continue",
        f"G1 X{state['x']:.3f} Y{state['y']:.3f} F12000",
        f"G1 Z{target_z:.3f} F600",
        "G1 E1.2 F1800",
    ]

    if state["abs_e"]:
        resume_lines.append("M82")
        resume_lines.append(f"G92 E{state['e']:.5f}")
    else:
        resume_lines.append("M83")

    if not state["abs_xyz"]:
        resume_lines.append("G91")

    resume_lines.append(f"G1 F{state['f']:.0f}")
    resume_lines.append(f"; === RESUME ORIGINAL GCODE FROM LINE {state['resume_line']} ===")
    resume_lines.append("")

    base = os.path.basename(gcode_path)
    stem, ext_name = os.path.splitext(base)
    stem = re.sub(r"_SMART_RESUME_L\d+$", "", stem)
    out_name = f"{stem}_SMART_RESUME_L{state['layer']}{ext_name}"
    out_path = os.path.join(GCODES_DIR, out_name)

    with open(out_path, "wb") as f:
        f.write(header_bytes)
        f.write(("\n".join(resume_lines)).encode("utf-8"))
        f.writelines(raw_lines[stop_line_idx:])

    return out_name, out_path


def klippy_start_print_async(filename, delay=0.8):
    """Spawn a detached helper so SDCARD_PRINT_FILE runs after RUN_SHELL_COMMAND returns."""
    import subprocess
    helper = (
        "import socket, json, sys, time; "
        "time.sleep(float(sys.argv[3])); "
        "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); "
        "s.settimeout(5); "
        "s.connect(sys.argv[1]); "
        "q = chr(34); "
        "script = f'SDCARD_PRINT_FILE FILENAME={q}{sys.argv[2]}{q}'; "
        "payload = {'id': 1, 'method': 'gcode/script', 'params': {'script': script}}; "
        "s.sendall((json.dumps(payload) + chr(3)).encode('utf-8')); "
        "s.recv(4096); s.close()"
    )
    subprocess.Popen(
        [sys.executable, "-c", helper, KLIPPY_SOCK, filename, str(delay)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def print_eval_summary(gcode_path, source_desc, state):
    print("=== SMART_RESUME EVAL RESULT ===")
    print(f"Source     : {os.path.basename(gcode_path)}")
    print(f"Detection  : {source_desc}")
    print(f"Resume At  : Line {state['resume_line']} / {state['total_lines']} (byte {state['resume_byte']})")
    print(f"Layer      : {state['layer']} | Feature: {state['feature_type'] or 'unknown'}")
    print(f"Position   : X={state['x']:.3f}  Y={state['y']:.3f}  Z={state['z']:.3f} (layer_z={state['layer_z']:.3f})")
    print(f"Temps/Fan  : Bed={state['bed_temp']:.0f}C  Nozzle={state['ext_temp']:.0f}C  Fan={state['fan_speed']}/255")
    print(f"Extrusion  : {'M82 (absolute)' if state['abs_e'] else 'M83 (relative)'} | Feedrate: F{state['f']:.0f}")
    if state["velocity_limit_cmd"]:
        print(f"Dynamics   : {state['velocity_limit_cmd']}")
    if state["active_object"]:
        print(f"Active Obj : {state['active_object']}")


def main():
    p = argparse.ArgumentParser(description="Smart Resume G-code Eval & Recovery")
    p.add_argument("action", choices=["eval", "build"], help="eval (dry-run) or build (generate resume gcode)")
    p.add_argument("--file", default="", help="G-code filename (optional; auto-detected if empty)")
    p.add_argument("--byte-pos", type=int, default=None, help="Target byte offset")
    p.add_argument("--line", type=int, default=None, help="Target 1-based line number")
    p.add_argument("--layer", type=int, default=None, help="Target layer number")
    p.add_argument("--no-z-home", type=int, default=1, help="1=NO Z home (SET_KINEMATIC_POSITION), 0=full G28")
    p.add_argument("--z-lift", type=float, default=15.0, help="Safe Z lift above current Z (mm)")
    p.add_argument("--z-override", type=float, default=None, help="Override evaluated Z height (mm)")
    p.add_argument("--start", type=int, default=0, help="1=start printing immediately after build")

    args = p.parse_args()
    gcode_path, mode, target, source_desc = auto_detect_target(
        explicit_file=args.file or None,
        byte_pos=args.byte_pos,
        line_num=args.line,
        layer_num=args.layer,
    )
    state, raw_lines, stop_idx = eval_gcode_to_target(gcode_path, mode, target)
    print_eval_summary(gcode_path, source_desc, state)

    if args.action == "eval":
        print("Dry-run complete. No files written, printer not moved.")
        return

    out_name, out_path = build_resume_gcode(
        gcode_path,
        state,
        raw_lines,
        stop_idx,
        no_z_home=bool(args.no_z_home),
        z_lift=args.z_lift,
        z_override=args.z_override,
    )
    print(f"Generated  : {out_name} ({os.path.getsize(out_path)} bytes)")

    if args.start:
        klippy_start_print_async(out_name)
        print(f"STARTED    : {out_name}")
    else:
        print("Ready. Inspect or start from Mainsail/Fluidd, or run SMART_RESUME to auto-start.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"SMART_RESUME ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
