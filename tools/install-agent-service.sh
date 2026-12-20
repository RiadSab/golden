#!/usr/bin/env bash
# Installs the agent as a systemd user service that survives crashes and reboots.
# Usage: tools/install-agent-service.sh   (from the repository, as your own user)
set -euo pipefail

repo="$(cd "$(dirname "$0")/.." && pwd)"
unit_dir="$HOME/.config/systemd/user"

if [ ! -f "$repo/.env" ]; then
  echo "Missing $repo/.env (copy .env.example and fill it in)." >&2
  exit 1
fi
chmod 600 "$repo/.env"
chmod +x "$repo/tools/install-runner.sh" "$repo/tools/inhibit-sleep.sh"

mkdir -p "$unit_dir"
sed "s#%h/golden#$repo#g" "$repo/tools/golden-agent.service" > "$unit_dir/golden-agent.service"

systemctl --user daemon-reload
systemctl --user enable --now golden-agent.service

# Keep user services running without an open session, and start them at boot.
if ! loginctl show-user "$USER" --property=Linger | grep -q "yes"; then
  echo "Enabling linger (may ask for your password)..."
  loginctl enable-linger "$USER"
fi

# Before the status line: under pipefail it exits non-zero when the agent is not
# running yet, and the laptop must stay awake either way.
echo "Installing root sleep/lid inhibitor (golden-stay-awake.service)..."
"$repo/tools/install-runner.sh" --stay-awake

systemctl --user --no-pager status golden-agent.service | head -n 5
echo "Logs: journalctl --user -u golden-agent -f   or   $repo/agent-data/agent.log"
