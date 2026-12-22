#!/bin/sh
# Installs Heimdallr for the current user, running from this folder. No root needed.
set -eu
project=$(cd "$(dirname "$0")" && pwd)
app=io.github.michelezonca.Heimdallr
data=${XDG_DATA_HOME:-$HOME/.local/share}
config=${XDG_CONFIG_HOME:-$HOME/.config}
python=/usr/bin/python3 # the system's, because PyGObject belongs to it

if ! "$python" -c '
import gi
for name, version in ("Gtk", "4.0"), ("Adw", "1"), ("Vte", "3.91"):
    gi.require_version(name, version)
from gi.repository import Adw, Gtk, Vte
if Gtk.check_version(4, 12, 0) is not None or not Adw.AlertDialog:
    raise SystemExit(1)
' 2>/dev/null; then
    echo "Heimdallr needs PyGObject, GTK 4.12+, libadwaita 1.5+ and VTE for GTK 4." >&2
    echo "  sudo apt install python3-venv openssh-client python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-vte-3.91" >&2
    exit 1
fi
command -v ssh >/dev/null || { echo "Install the OpenSSH client first." >&2; exit 1; }

venv_python="$project/.venv/bin/python"
if command -v uv >/dev/null; then
    uv venv --quiet --allow-existing --system-site-packages --python "$python" "$project/.venv"
    uv pip install --quiet --python "$venv_python" --editable "$project"
else
    "$python" -m venv --system-site-packages "$project/.venv"
    # Bootstrap the installer from a fixed, trusted index before using local pip settings.
    PIP_CONFIG_FILE=/dev/null "$venv_python" -m pip --isolated install --quiet --upgrade \
        --no-deps --only-binary=:all: --index-url https://pypi.org/simple 'pip==26.3.1'
    "$venv_python" -m pip install --quiet --editable "$project"
fi

icons=$data/icons/hicolor/scalable/apps
mkdir -p "$HOME/.local/bin" "$data/applications" "$icons" "$config/systemd/user"
rm -f "$data/applications/io.github.heimdallr.Heimdallr.desktop" # the former name
ln -sfn "$project/.venv/bin/heimdallr" "$HOME/.local/bin/heimdallr"
"$python" - "$project" "$data/applications/$app.desktop" "$config/systemd/user/heimdallr.service" <<'PY'
import sys
from pathlib import Path

project, desktop, service = map(Path, sys.argv[1:])
executable = str(project / ".venv/bin/python")

# Desktop entries have a string escape layer before parsing Exec quoting.
desktop_exec = "".join("\\" + ch if ch in '\\"$`' else ch for ch in executable)
desktop_exec = desktop_exec.replace("\\", "\\\\").replace("%", "%%")
desktop_exec = desktop_exec.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
# systemd uses C-style quoting and expands percent specifiers.
service_exec = executable.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
service_exec = service_exec.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")

for template, destination, argument in (
    (desktop.name, desktop, desktop_exec),
    (service.name, service, service_exec),
):
    source = (project / "data" / template).read_text(encoding="utf-8")
    destination.write_text(source.replace("@EXECUTABLE@", argument), encoding="utf-8")
PY
cp "$project/data/$app.svg" "$icons/$app.svg"
touch "$data/icons/hicolor" # tells GTK to look again
if command -v systemctl >/dev/null; then
    systemctl --user daemon-reload || true
fi

echo "Done. Connect your agent, for example:"
echo '  claude mcp add --scope user heimdallr -- "$HOME/.local/bin/heimdallr" mcp'
echo "Then open the window: heimdallr"
