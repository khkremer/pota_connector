#!/bin/bash
# Install the connector as a macOS login service.
#
# launchd rather than a screen session with a restart loop: it starts the connector at
# login without a terminal, restarts it whenever it exits for any reason, and throttles
# a crash loop instead of spinning.
#
#   ./install-launchd.sh            install and start
#   ./install-launchd.sh --uninstall
#
set -euo pipefail

LABEL="net.khk.pota-connector"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ "${1:-}" = "--uninstall" ]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  echo "removed $LABEL"
  exit 0
fi

# Apple's python3 rather than whichever one is first on PATH today: a login service
# should not break because Homebrew or MacPorts moved. The connector needs only the
# standard library, so the system interpreter is sufficient.
PYTHON=/usr/bin/python3
[ -x "$PYTHON" ] || { echo "no $PYTHON — edit this script to point at your python3"; exit 1; }

[ -f "$HERE/config.json" ] || {
  echo "no config.json in $HERE — copy config.json.example and edit it first"; exit 1; }
"$PYTHON" -c "import json,sys; json.load(open('$HERE/config.json'))" || {
  echo "config.json is not valid JSON"; exit 1; }

PORT=$("$PYTHON" -c "import json;print(json.load(open('$HERE/config.json')).get('port',8073))")
if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "WARNING: something is already listening on port $PORT."
  echo "         Stop it first, or the service will fail to start."
fi

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"

cat > "$PLIST" <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>

  <key>ProgramArguments</key>
  <array>
    <string>$PYTHON</string>
    <string>$HERE/pota_connector.py</string>
    <string>$HERE/config.json</string>
  </array>

  <!-- logFileName in config.json may be relative; this is what it is relative to. -->
  <key>WorkingDirectory</key>
  <string>$HERE</string>

  <key>RunAtLoad</key>
  <true/>

  <!-- Restart whenever it exits, however it exits. launchd will not respawn faster
       than every 10 seconds, so a persistent failure throttles rather than spins. -->
  <key>KeepAlive</key>
  <true/>

  <key>StandardOutPath</key>
  <string>$HOME/Library/Logs/pota-connector.log</string>
  <key>StandardErrorPath</key>
  <string>$HOME/Library/Logs/pota-connector.log</string>
</dict>
</plist>
PLIST_EOF

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
launchctl kickstart -k "gui/$(id -u)/$LABEL"

sleep 1
echo
echo "installed $LABEL"
echo "  plist   $PLIST"
echo "  log     $HOME/Library/Logs/pota-connector.log"
echo
if curl -fsS "http://127.0.0.1:$PORT/api/v1/health" >/dev/null 2>&1; then
  echo "  running — health check answered on port $PORT"
else
  echo "  NOT answering on port $PORT yet; check the log above"
fi
echo
echo "  status    launchctl print gui/$(id -u)/$LABEL | head -20"
echo "  restart   launchctl kickstart -k gui/$(id -u)/$LABEL"
echo "  stop      ./install-launchd.sh --uninstall"
