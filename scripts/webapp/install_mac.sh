#!/bin/bash
# One-time setup of the private web app on the Mac mini.
#   - starts the app at login (LaunchAgent), listening on 127.0.0.1:8787 only
#   - publishes it to your Tailscale devices only, over HTTPS (tailscale serve)
#   - allows only your Tailscale login (WEBAPP_ALLOWED_LOGIN in .env)
#   - restarts the Telegram bot if it runs as a LaunchAgent, to load the new code
# Run from Terminal:  bash ~/Cash-Monitoring/scripts/webapp/install_mac.sh
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
PY="$REPO/venv/bin/python"
[ -x "$PY" ] || { echo "Non trovo $PY: crea prima il venv del bot."; exit 1; }

if command -v tailscale >/dev/null 2>&1; then
  TS="$(command -v tailscale)"
else
  TS="/Applications/Tailscale.app/Contents/MacOS/Tailscale"
fi
[ -x "$TS" ] || { echo "Non trovo il comando tailscale."; exit 1; }

STATUS="$("$TS" status --json)"
LOGIN="$(printf '%s' "$STATUS" | "$PY" -c 'import json,sys; d=json.load(sys.stdin); print(d["User"][str(d["Self"]["UserID"])]["LoginName"])')"
HOSTNAME="$(printf '%s' "$STATUS" | "$PY" -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')"

touch "$REPO/.env"
if ! grep -q '^WEBAPP_ALLOWED_LOGIN=' "$REPO/.env"; then
  printf '\nWEBAPP_ALLOWED_LOGIN=%s\n' "$LOGIN" >> "$REPO/.env"
fi
mkdir -p "$REPO/data/report"

PLIST="$HOME/Library/LaunchAgents/com.cashmonitoring.webapp.plist"
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.cashmonitoring.webapp</string>
  <key>ProgramArguments</key>
  <array><string>$PY</string><string>-m</string><string>cashmon.web.app</string></array>
  <key>WorkingDirectory</key><string>$REPO</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$REPO/webapp.log</string>
  <key>StandardErrorPath</key><string>$REPO/webapp.error.log</string>
</dict>
</plist>
EOF
launchctl bootout "gui/$(id -u)" "$PLIST" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"

"$TS" serve --bg 8787

# Restart the bot so it picks up the new code (only if it runs as a LaunchAgent).
for f in "$HOME"/Library/LaunchAgents/*.plist; do
  [ "$f" = "$PLIST" ] && continue
  if grep -q "cashmon.bot" "$f" 2>/dev/null; then
    label="$(/usr/libexec/PlistBuddy -c 'Print :Label' "$f")"
    launchctl kickstart -k "gui/$(id -u)/$label" && echo "Bot riavviato ($label)."
  fi
done

sleep 2
if curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8787/ | grep -q 403; then
  echo "App attiva (risponde 403 in locale: corretto, accetta solo il tuo login Tailscale)."
else
  echo "Attenzione: l'app non risponde come previsto, guarda $REPO/webapp.error.log"
fi
echo
echo "Indirizzo da aprire sull'iPhone (con Tailscale acceso): https://$HOSTNAME"
echo "Login autorizzato: $LOGIN"
