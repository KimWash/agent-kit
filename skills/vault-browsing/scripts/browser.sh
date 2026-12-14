#!/usr/bin/env bash
# Persistent headless Chromium for vault-browsing. Logins/cookies survive between scripts.
#   browser.sh up | down | status | restart
set -euo pipefail
PORT="${VAULT_BROWSER_PORT:-9222}"
STATE="${VAULT_BROWSER_HOME:-$HOME/.cache/vault-browser}"
PROFILE="$STATE/profile"
LOG="$STATE/chromium.log"
BIN="${CHROMIUM_BIN:-$(command -v chromium || command -v chromium-browser || command -v google-chrome)}"

STEALTH="${VAULT_BROWSER_STEALTH:-1}"
LOCALE="${VAULT_BROWSER_LOCALE:-ko-KR,ko,en-US,en}"

alive() { curl -fs "http://127.0.0.1:$PORT/json/version" >/dev/null 2>&1; }

up() {
  if alive; then echo "browser already up: http://127.0.0.1:$PORT"; return; fi
  mkdir -p "$PROFILE"; chmod 700 "$STATE"
  local extra=()
  if [ "$STEALTH" != 0 ]; then
    # Launch-level stealth: persists between harness connections (page-level evasions don't).
    # UA matches what the stealth user-agent-override evasion sets per page (maskLinux → Windows).
    local major; major="$("$BIN" --version 2>/dev/null | grep -oE '[0-9]+' | head -1)"
    extra+=(--disable-blink-features=AutomationControlled
            --user-agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${major:-150}.0.0.0 Safari/537.36")
  fi
  setsid nohup "$BIN" --headless=new \
    --remote-debugging-address=127.0.0.1 --remote-debugging-port="$PORT" \
    --user-data-dir="$PROFILE" --no-first-run --no-default-browser-check \
    --window-size=1280,900 --lang="${LOCALE%%,*}" --accept-lang="$LOCALE" \
    "${extra[@]}" about:blank >"$LOG" 2>&1 < /dev/null &
  for _ in $(seq 1 50); do alive && { echo "browser up: http://127.0.0.1:$PORT (profile $PROFILE)"; return; }; sleep 0.2; done
  echo "browser failed to start; see $LOG" >&2; exit 1
}

down() {
  pkill -f -- "--user-data-dir=$PROFILE" && echo "browser stopped" || echo "browser not running"
}

case "${1:-status}" in
  up) up ;;
  down) down ;;
  restart) down; sleep 1; up ;;
  status) alive && echo "up: http://127.0.0.1:$PORT" || echo "down" ;;
  *) echo "usage: $0 up|down|status|restart" >&2; exit 2 ;;
esac
