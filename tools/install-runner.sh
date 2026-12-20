#!/usr/bin/env bash
# Dual-laptop self-hosted pipeline runner verifier, root stay-awake installer,
# and registration helper for pool-equipe-golden.
#
# Architecture:
#   - Primary laptop:   golden-agent.service (user) + golden-stay-awake.service (root) + runner #1
#   - Secondary laptop: golden-stay-awake.service (root, no AI agent) + runner #2
#
# Why golden-stay-awake.service runs as a root system unit:
#   Ubuntu's polkit rules (org.freedesktop.login1.policy) only grant sleep and
#   lid-switch inhibitor locks to unprivileged processes when a desktop session
#   is actively logged in (allow_any = auth_admin_keep / no). A root system unit
#   always receives idle:sleep:handle-lid-switch at boot, even at the login screen.
#
# Usage:
#   tools/install-runner.sh --check
#   tools/install-runner.sh --stay-awake
#   tools/install-runner.sh --allow-sleep
#   AZDO_PAT=... tools/install-runner.sh --register ~/azagent [--name golden-2] [--pool pool-equipe-golden] [--org-url URL]
set -euo pipefail

repo="$(cd "$(dirname "$0")/.." && pwd)"
export PATH="$HOME/.local/bin:$PATH"

mode=""
agent_dir=""
pool="${AZDO_AGENT_POOL:-pool-equipe-golden}"
org_url="${AZDO_ORG_URL:-https://dev.azure.com/Hackshield-DevOps}"
host_short="$(hostname -s 2>/dev/null || echo runner)"
runner_name="golden-${host_short}"

usage() {
  cat <<'EOF'
Usage:
  tools/install-runner.sh --check
      Verify local binaries required by pipelines/deploy.yml, destroy.yml and ci.yml.

  tools/install-runner.sh --stay-awake
      Install and start /etc/systemd/system/golden-stay-awake.service (root) so the
      laptop never idle-suspends or sleeps on lid-close, even before login after reboot.

  tools/install-runner.sh --allow-sleep
      Stop and remove golden-stay-awake.service to restore normal laptop sleep.

  AZDO_PAT=... tools/install-runner.sh --register DIR [--name NAME] [--pool POOL] [--org-url URL]
      Configure an unpacked Azure Pipelines self-hosted agent in DIR against POOL.
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --check)
      mode="check"
      shift
      ;;
    --stay-awake)
      mode="stay-awake"
      shift
      ;;
    --allow-sleep)
      mode="allow-sleep"
      shift
      ;;
    --register)
      mode="register"
      agent_dir="${2:?--register requires an agent directory}"
      shift 2
      ;;
    --name)
      runner_name="${2:?--name requires a value}"
      shift 2
      ;;
    --pool)
      pool="${2:?--pool requires a value}"
      shift 2
      ;;
    --org-url)
      org_url="${2:?--org-url requires a value}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [ -z "$mode" ]; then
  usage >&2
  exit 2
fi

check_prerequisites() {
  local failures=0
  for cmd in python3 git curl tar sha256sum terraform ansible-playbook; do
    if command -v "$cmd" >/dev/null 2>&1; then
      echo "[OK]   $cmd ($(command -v "$cmd"))"
    else
      echo "[FAIL] $cmd is missing from PATH"
      failures=$((failures + 1))
    fi
  done

  if python3 -m venv --help >/dev/null 2>&1; then
    echo "[OK]   python3 -m venv available"
  else
    echo "[FAIL] python3-venv is missing (sudo apt install python3-venv)"
    failures=$((failures + 1))
  fi

  if command -v ansible-galaxy >/dev/null 2>&1; then
    local collections=""
    collections="$(ansible-galaxy collection list 2>/dev/null || true)"
    if grep -q "community.postgresql" <<<"$collections"; then
      echo "[OK]   ansible collection community.postgresql installed"
    else
      echo "[FAIL] community.postgresql missing (run: ansible-galaxy collection install -r ansible/requirements.yml)"
      failures=$((failures + 1))
    fi
  else
    echo "[FAIL] ansible-galaxy is missing"
    failures=$((failures + 1))
  fi

  if [ "$failures" -gt 0 ]; then
    echo "$failures prerequisite check(s) failed." >&2
    return 1
  fi
  echo "All pipeline runner prerequisites are ready."
}

install_stay_awake() {
  local legacy_user_unit="$HOME/.config/systemd/user/golden-stay-awake.service"
  if [ -f "$legacy_user_unit" ]; then
    systemctl --user disable --now golden-stay-awake.service 2>/dev/null || true
    rm -f "$legacy_user_unit"
    systemctl --user daemon-reload 2>/dev/null || true
  fi

  sudo install -m 0644 "$repo/tools/golden-stay-awake.service" /etc/systemd/system/golden-stay-awake.service
  sudo systemctl daemon-reload
  sudo systemctl enable --now golden-stay-awake.service

  systemctl --no-pager status golden-stay-awake.service | head -n 5
  echo "Restore normal sleep anytime with: tools/install-runner.sh --allow-sleep"
}

remove_stay_awake() {
  if [ -f /etc/systemd/system/golden-stay-awake.service ]; then
    sudo systemctl disable --now golden-stay-awake.service || true
    sudo rm -f /etc/systemd/system/golden-stay-awake.service
    sudo systemctl daemon-reload
  fi
  local legacy_user_unit="$HOME/.config/systemd/user/golden-stay-awake.service"
  if [ -f "$legacy_user_unit" ]; then
    systemctl --user disable --now golden-stay-awake.service 2>/dev/null || true
    rm -f "$legacy_user_unit"
    systemctl --user daemon-reload 2>/dev/null || true
  fi
  echo "golden-stay-awake.service removed; normal laptop suspend/lid sleep restored."
}

register_runner() {
  check_prerequisites

  if [ ! -x "$agent_dir/config.sh" ]; then
    echo "Missing $agent_dir/config.sh." >&2
    echo "Download the Linux x64 agent package from Azure DevOps:" >&2
    echo "  $org_url/_settings/agentpools -> $pool -> New agent -> Linux x64" >&2
    echo "Unpack it into $agent_dir, then re-run this command." >&2
    exit 1
  fi

  local pat="${AZDO_PAT:-}"
  if [ -z "$pat" ]; then
    if [ -t 0 ]; then
      printf "Azure DevOps PAT (Agent Pools Read & Manage): " >&2
      read -r -s pat
      printf "\n" >&2
    fi
  fi
  if [ -z "$pat" ]; then
    echo "AZDO_PAT is required in the environment (or interactive prompt)." >&2
    exit 1
  fi

  (
    cd "$agent_dir"
    ./config.sh --unattended \
      --url "$org_url" \
      --auth pat \
      --token "$pat" \
      --pool "$pool" \
      --agent "$runner_name" \
      --work _work \
      --replace \
      --acceptTeeEula
  )

  echo "Runner '$runner_name' registered in pool '$pool'."
  echo "To run as a system service: (cd \"$agent_dir\" && sudo ./svc.sh install && sudo ./svc.sh start)"
  echo "And keep this laptop awake: tools/install-runner.sh --stay-awake"
}

case "$mode" in
  check)
    check_prerequisites
    ;;
  stay-awake)
    install_stay_awake
    ;;
  allow-sleep)
    remove_stay_awake
    ;;
  register)
    register_runner
    ;;
esac
