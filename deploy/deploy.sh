#!/usr/bin/env bash
# One command to a Linux VM on any cloud:   deploy/deploy.sh user@host
#
# Needs on this machine: Docker CLI with the Compose plugin, and SSH access to the VM.
# Needs on the VM: Docker Engine, and this user allowed to use it. Nothing else is installed there:
# the image is built on the VM from this checkout, through Docker's SSH transport.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
env_file="$root/deploy/.env"
required=(POSTGRES_PASSWORD HARNESS_APP_PASSWORD HARNESS_CODE_KEY HARNESS_API_KEY HARNESS_TENANT_ID
          HARNESS_RULES HARNESS_RECORD_URL HARNESS_MAILBOX_URL)

fail() { echo "$1" >&2; exit 2; }
value() { awk -F= -v k="$1" '$1 == k { sub(/^[^=]*=/, ""); sub(/[[:space:]]+#.*$/, ""); v = $0 } END { print v }' "$env_file"; }

[[ $# -eq 1 ]] || fail "Usage: $0 user@host"
target="$1"
[[ "$target" =~ ^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+$ ]] || fail "Pass an SSH target as user@host, without a scheme or a path."
[[ -f "$env_file" ]] || fail "Missing deploy/.env. Copy deploy/.env.example there and fill it in."

for key in "${required[@]}"; do
  v="$(value "$key")"
  [[ -n "$v" ]] || fail "Set $key in deploy/.env."
  [[ "$v" != "change-me" ]] || fail "$key in deploy/.env still reads change-me."
done
[[ -f "$root/$(value HARNESS_RULES)" ]] || fail "HARNESS_RULES points at a file that is not in this checkout."
mode="$(value BOOKING_MODE)"
[[ -z "$mode" || "$mode" == "dry_run" || "$mode" == "real" ]] || fail "BOOKING_MODE must be dry_run or real."

command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1 || fail "Docker CLI with the Compose plugin is required on this machine."
ssh -o BatchMode=yes -o ConnectTimeout=10 "$target" 'docker info >/dev/null' \
  || fail "No Docker Engine reachable over SSH at $target. Install Docker on the VM and let this user run it."

# Check the rules file before anything is touched on the server.
if command -v python3 >/dev/null 2>&1 && python3 -c 'import yaml, jsonschema' 2>/dev/null; then
  (cd "$root" && python3 -m harness.validate "$(value HARNESS_RULES)") || fail "The rules file does not validate."
fi

export DOCKER_HOST="ssh://$target"
docker compose --project-name voice-agent-harness --env-file "$env_file" \
  --file "$root/deploy/compose.cloud.yml" up --detach --build --wait

port="$(value HOST_PORT)"
echo "Healthy. The engine listens on VM port ${port:-8080} (booking mode: ${mode:-dry_run})."
echo "Put TLS in front of it and give the voice platform the bearer key from deploy/.env."
