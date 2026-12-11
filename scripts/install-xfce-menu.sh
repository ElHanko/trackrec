#!/usr/bin/env bash
set -euo pipefail

command -v python3 >/dev/null 2>&1 || { echo "Missing command: python3" >&2; exit 3; }

USER_HOME="${HOME}"

APP_DIR="$USER_HOME/.local/share/applications"
DIR_DIR="$USER_HOME/.local/share/desktop-directories"
MENU_DIR="$USER_HOME/.config/menus/applications-merged"
LAUNCHER_DIR="$USER_HOME/.local/bin/trackrec-launcher"

mkdir -p "$APP_DIR" "$DIR_DIR" "$MENU_DIR" "$LAUNCHER_DIR"

cat > "$DIR_DIR/trackrec.directory" <<'EOD'
[Desktop Entry]
Version=1.0
Type=Directory
Name=Trackrec
Comment=Trackrec tools
Icon=multimedia-volume-control
EOD

cat > "$MENU_DIR/trackrec.menu" <<'EOD'
<!DOCTYPE Menu PUBLIC "-//freedesktop//DTD Menu 1.0//EN"
 "http://www.freedesktop.org/standards/menu-spec/1.0/menu.dtd">
<Menu>
  <Name>Applications</Name>

  <Menu>
    <Name>Multimedia</Name>

    <Menu>
      <Name>Trackrec</Name>
      <Directory>trackrec.directory</Directory>

      <Include>
        <Category>X-Trackrec</Category>
      </Include>
    </Menu>
  </Menu>
</Menu>
EOD

# -------------------------------
# Launcher scripts
# -------------------------------

cat > "$LAUNCHER_DIR/spotify-record.sh" <<'EOD'
#!/usr/bin/env bash
set -uo pipefail

echo "Starting trackrec recording for Spotify..."
echo "Make sure Spotify is already playing before starting."
echo

"$HOME/.local/bin/trackrec" run spotify
rc=$?

echo
read -r -p "Press Enter to close..."
exit "$rc"
EOD

cat > "$LAUNCHER_DIR/status-watch.sh" <<'EOD'
#!/usr/bin/env bash
set -euo pipefail
exec "$HOME/.local/bin/trackrec" status --watch
EOD

cat > "$LAUNCHER_DIR/tui.sh" <<'EOD'
#!/usr/bin/env bash
set -uo pipefail

echo "Starting trackrec TUI..."
echo

"$HOME/.local/bin/trackrec" tui
rc=$?

echo
echo "trackrec tui exited with code: $rc"
read -r -p "Press Enter to close..."
exit "$rc"
EOD

cat > "$LAUNCHER_DIR/enrich-recordings.sh" <<'EOD'
#!/usr/bin/env bash
set -uo pipefail

"$HOME/.local/bin/trackrec" enrich --write --set-year --set-date --set-genre

rc=$?
echo
read -r -p "Press Enter to close..."
exit "$rc"
EOD

cat > "$LAUNCHER_DIR/normalize-dj.sh" <<'EOD'
#!/usr/bin/env bash
set -uo pipefail

"$HOME/.local/bin/trackrec" normalize --write --preset dj --suffix DJ

rc=$?
echo
read -r -p "Press Enter to close..."
exit "$rc"
EOD

cat > "$LAUNCHER_DIR/stop.sh" <<'EOD'
#!/usr/bin/env bash
set -uo pipefail

"$HOME/.local/bin/trackrec" stop

rc=$?
echo
read -r -p "Press Enter to close..."
exit "$rc"
EOD

cat > "$LAUNCHER_DIR/listen-on.sh" <<'EOD'
#!/usr/bin/env bash
set -uo pipefail

"$HOME/.local/bin/trackrec" listen on

rc=$?
echo
read -r -p "Press Enter to close..."
exit "$rc"
EOD

cat > "$LAUNCHER_DIR/listen-off.sh" <<'EOD'
#!/usr/bin/env bash
set -uo pipefail

"$HOME/.local/bin/trackrec" listen off

rc=$?
echo
read -r -p "Press Enter to close..."
exit "$rc"
EOD

chmod 755 \
  "$LAUNCHER_DIR/spotify-record.sh" \
  "$LAUNCHER_DIR/status-watch.sh" \
  "$LAUNCHER_DIR/tui.sh" \
  "$LAUNCHER_DIR/enrich-recordings.sh" \
  "$LAUNCHER_DIR/normalize-dj.sh" \
  "$LAUNCHER_DIR/stop.sh" \
  "$LAUNCHER_DIR/listen-on.sh" \
  "$LAUNCHER_DIR/listen-off.sh"

# -------------------------------
# Desktop entries
# -------------------------------

# Desktop Entry quoting applies before Exec argument quoting.
escaped_launcher_dir="$(python3 -B - "$LAUNCHER_DIR" <<'PYTHON'
import sys
path = sys.argv[1]
path = "".join("\\" + c if c in '\\"`$' else c for c in path)
print(path.replace("\\", "\\\\").replace("%", "%%"))
PYTHON
)"

write_entry() {
  local tool="$1" name="$2" comment="$3" icon="$4"
  cat > "$APP_DIR/trackrec-$tool.desktop" <<ENTRY
[Desktop Entry]
Version=1.0
Type=Application
Name=Trackrec $name
Comment=$comment
Exec="$escaped_launcher_dir/$tool.sh"
Icon=$icon
Terminal=true
Categories=X-Trackrec;
ENTRY
  chmod 644 "$APP_DIR/trackrec-$tool.desktop"
}

write_entry spotify-record 'Spotify Record' 'Start recording Spotify with trackrec' media-record
write_entry status-watch 'Status Watch' 'Watch live trackrec status' utilities-system-monitor
write_entry tui TUI 'Open the trackrec terminal interface' utilities-terminal
write_entry normalize-dj 'Normalize DJ' 'Normalize recordings with DJ preset and DJ suffix' audio-x-generic
write_entry stop 'Stop Recording' 'Stop running trackrec recorder' process-stop
write_entry listen-on 'Monitoring On' 'Enable trackrec monitoring loopback' audio-volume-high
write_entry listen-off 'Monitoring Off' 'Disable trackrec monitoring loopback' audio-volume-muted
if [[ -x "$USER_HOME/.local/lib/trackrec/trackrec-enrich" &&
      -x "$USER_HOME/.local/lib/trackrec/trackrec-enrich-spot" &&
      -f "$USER_HOME/.local/lib/trackrec/trackrec-enrich-spot.py" ]]; then
  write_entry enrich-recordings 'Enrich Recordings' 'Enrich recordings with Spotify metadata' audio-tape
else
  rm -f -- "$APP_DIR/trackrec-enrich-recordings.desktop" "$LAUNCHER_DIR/enrich-recordings.sh"
fi
chmod 644 "$DIR_DIR/trackrec.directory"

echo
echo "Trackrec XFCE menu installed."
echo
echo "Launcher scripts:"
echo "  $LAUNCHER_DIR"
echo
echo "Menu entries:"
echo "  $APP_DIR"
echo
echo "If duplicates were shown before, clear old cache with:"
echo "  rm -f ~/.cache/xfce4/desktop/menu-cache/*"
echo "Then reload:"
echo "  xfdesktop --reload"