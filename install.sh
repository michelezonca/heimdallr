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
' 2>/dev/null; then
    echo "The graphical libraries are missing. On Debian/Ubuntu:" >&2
    echo "  sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-vte-3.91" >&2
    exit 1
fi

if command -v uv >/dev/null; then
    uv venv --quiet --allow-existing --system-site-packages --python "$python" "$project/.venv"
    uv pip install --quiet --python "$project/.venv/bin/python" --editable "$project"
else
    "$python" -m venv --system-site-packages "$project/.venv"
    "$project/.venv/bin/pip" install --quiet --editable "$project"
fi

icons=$data/icons/hicolor/scalable/apps
mkdir -p "$HOME/.local/bin" "$data/applications" "$icons" "$config/systemd/user"
rm -f "$data/applications/io.github.heimdallr.Heimdallr.desktop" # the former name
ln -sf "$project/.venv/bin/heimdallr" "$HOME/.local/bin/heimdallr"
sed "s|@PROJECT@|$project|" "$project/data/$app.desktop" >"$data/applications/$app.desktop"
cp "$project/data/$app.svg" "$icons/$app.svg"
touch "$data/icons/hicolor" # tells GTK to look again
sed "s|@PROJECT@|$project|" "$project/data/heimdallr.service" >"$config/systemd/user/heimdallr.service"
systemctl --user daemon-reload || true

echo "Done. Connect your agent, for example:"
echo "  claude mcp add --scope user heimdallr -- $project/.venv/bin/heimdallr mcp"
echo "Then open the window: heimdallr"
