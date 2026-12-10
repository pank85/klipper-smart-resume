#!/usr/bin/env bash
set -euo pipefail

PRINTER_DATA="${PRINTER_DATA:-$HOME/printer_data}"
CFG_DIR="$PRINTER_DATA/config"
SCRIPTS_DIR="$CFG_DIR/scripts"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

mkdir -p "$SCRIPTS_DIR"

cp "$REPO_DIR/scripts/smart_resume.py" "$SCRIPTS_DIR/smart_resume.py"
chmod +x "$SCRIPTS_DIR/smart_resume.py"

sed "s|/home/pi/printer_data/config/scripts/smart_resume.py|$SCRIPTS_DIR/smart_resume.py|g" \
    "$REPO_DIR/config/smart_resume.cfg" > "$CFG_DIR/smart_resume.cfg"

if [ ! -f "$CFG_DIR/recovery_force_move.cfg" ]; then
    cp "$REPO_DIR/config/recovery_force_move.cfg" "$CFG_DIR/recovery_force_move.cfg"
fi

echo "Installed:"
echo "  - $SCRIPTS_DIR/smart_resume.py"
echo "  - $CFG_DIR/smart_resume.cfg"
echo "  - $CFG_DIR/recovery_force_move.cfg"
echo ""
echo "Next steps:"
echo "  1. Ensure gcode_shell_command is installed in Klipper (via KIAUH)."
echo "  2. Add these includes to $CFG_DIR/printer.cfg:"
echo "       [include recovery_force_move.cfg]"
echo "       [include smart_resume.cfg]"
echo "  3. Run RESTART in Klipper."
