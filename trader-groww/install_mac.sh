#!/bin/zsh
# Starts the Groww autotrade bot by itself at 09:05 IST, Monday to Friday.
# The Mac must be awake with the lid open (the job keeps it awake while it runs).
#   zsh trader-groww/install_mac.sh            install
#   zsh trader-groww/install_mac.sh remove     uninstall
set -e
REPO="$(cd "$(dirname "$0")/.." && pwd)"
PLIST="$HOME/Library/LaunchAgents/com.daytrader.groww.plist"
launchctl unload "$PLIST" 2>/dev/null || true
if [[ "$1" == "remove" ]]; then rm -f "$PLIST"; echo "Removed."; exit 0; fi
mkdir -p "$HOME/Library/LaunchAgents" "$REPO/trader/state"
DAYS=""
for d in 1 2 3 4 5; do
  DAYS+="<dict><key>Weekday</key><integer>$d</integer><key>Hour</key><integer>9</integer><key>Minute</key><integer>5</integer></dict>"
done
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.daytrader.groww</string>
  <key>ProgramArguments</key><array>
    <string>/bin/zsh</string><string>-ic</string>
    <string>cd "$REPO" &amp;&amp; (git pull -q || { echo "git pull failed: not trading on old code"; exit 1; }) &amp;&amp; caffeinate -dis python3 trader-groww/autotrade.py run; python3 trader-groww/autotrade.py status</string>
  </array>
  <key>StartCalendarInterval</key><array>$DAYS</array>
  <key>StandardOutPath</key><string>$REPO/trader/state/daily-run.log</string>
  <key>StandardErrorPath</key><string>$REPO/trader/state/daily-run.log</string>
</dict></plist>
EOF
launchctl load "$PLIST"
echo "Installed: the bot starts by itself at 09:05, Mon-Fri. Output: $REPO/trader/state/daily-run.log"
