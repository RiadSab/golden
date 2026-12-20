#!/usr/bin/env bash
# Runs a command under a systemd-inhibit lock so the laptop cannot idle-suspend
# or sleep on lid-close during unattended deployments or the final test.
#
# Degrades gracefully on WSL or headless sessions where systemd-logind / Polkit
# denies the lock: logs a warning and still execs the target command so the
# service never fails to start.
#
# Usage:
#   tools/inhibit-sleep.sh [--who NAME] [--why REASON] COMMAND [ARGS...]
#   tools/inhibit-sleep.sh --hold [--who NAME] [--why REASON]
set -euo pipefail

who="golden-agent"
why="Unattended DevOps hackathon agent and pipeline runner"
hold=false

while [ $# -gt 0 ]; do
  case "$1" in
    --who)
      who="${2:?--who requires a value}"
      shift 2
      ;;
    --why)
      why="${2:?--why requires a value}"
      shift 2
      ;;
    --hold)
      hold=true
      shift
      ;;
    --)
      shift
      break
      ;;
    -*)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
    *)
      break
      ;;
  esac
done

if [ "$hold" = true ] && [ $# -eq 0 ]; then
  set -- python3 -c "import signal, time; signal.signal(signal.SIGTERM, lambda *_: exit(0)); time.sleep(10**9)"
fi

if [ $# -eq 0 ]; then
  echo "Usage: $0 [--who NAME] [--why REASON] (--hold | COMMAND [ARGS...])" >&2
  exit 2
fi

if command -v systemd-inhibit >/dev/null 2>&1; then
  for locks in "idle:sleep:handle-lid-switch" "idle:sleep"; do
    if systemd-inhibit --what="$locks" --who="$who" --why="$why" --mode=block true 2>/dev/null; then
      exec systemd-inhibit --what="$locks" --who="$who" --why="$why" --mode=block "$@"
    fi
  done
  echo "warning: systemd-inhibit lock denied or unavailable; starting without OS sleep lock" >&2
else
  echo "warning: systemd-inhibit not installed; starting without OS sleep lock" >&2
fi

exec "$@"
