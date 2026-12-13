#!/usr/bin/env bash
# Create a throwaway .env for CI from .env.example: random letters-and-digits passwords for
# the four database roles, connection URLs rebuilt from them, ANTHROPIC_API_KEY empty.
# Prints key names only, never values. In GitHub Actions every generated password is also
# registered with ::add-mask:: so it is masked in later log output.
#
# Usage: bash scripts/ci-env.sh [--no-api-key] [OUTPUT]   (OUTPUT defaults to .env)
#   --no-api-key  drop the ANTHROPIC_API_KEY line entirely (the key then comes only from
#                 the environment of the step that needs it).
# Refuses to overwrite an existing OUTPUT.
set -euo pipefail

drop_key=0
if [ "${1:-}" = "--no-api-key" ]; then
  drop_key=1
  shift
fi
out="${1:-.env}"
example="${EXAMPLE:-.env.example}"

if [ -e "$out" ]; then
  echo "refusing to overwrite $out" >&2
  exit 1
fi

new_password() {
  # 24 hex characters: letters and digits only (they are embedded in URLs).
  openssl rand -hex 12
}

declare -A pw
for name in POSTGRES_PASSWORD APP_USER_PASSWORD AGENT_RO_PASSWORD TELEMETRY_WRITER_PASSWORD; do
  value=$(new_password)
  if [ "${GITHUB_ACTIONS:-}" = "true" ]; then
    echo "::add-mask::$value"
  fi
  pw[$name]=$value
done

port=$(sed -n 's/^PG_HOST_PORT=//p' "$example" | tail -n 1)
port=${port:-55432}
url() { echo "postgresql://$1:$2@127.0.0.1:$port/shop"; }

tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
while IFS= read -r line || [ -n "$line" ]; do
  key=${line%%=*}
  case "$key" in
    POSTGRES_PASSWORD | APP_USER_PASSWORD | AGENT_RO_PASSWORD | TELEMETRY_WRITER_PASSWORD)
      line="$key=${pw[$key]}" ;;
    AGENT_RO_DATABASE_URL) line="$key=$(url agent_ro "${pw[AGENT_RO_PASSWORD]}")" ;;
    TELEMETRY_DATABASE_URL) line="$key=$(url telemetry_writer "${pw[TELEMETRY_WRITER_PASSWORD]}")" ;;
    APP_DATABASE_URL) line="$key=$(url app_user "${pw[APP_USER_PASSWORD]}")" ;;
    ANTHROPIC_API_KEY)
      if [ "$drop_key" = 1 ]; then continue; fi
      line="ANTHROPIC_API_KEY=" ;;
  esac
  printf '%s\n' "$line" >>"$tmp"
done <"$example"

# Every key that must have been rewritten is present exactly once.
for key in POSTGRES_PASSWORD APP_USER_PASSWORD AGENT_RO_PASSWORD TELEMETRY_WRITER_PASSWORD \
  AGENT_RO_DATABASE_URL TELEMETRY_DATABASE_URL APP_DATABASE_URL; do
  if [ "$(grep -c "^$key=" "$tmp")" != 1 ]; then
    echo "expected exactly one $key line in $example" >&2
    exit 1
  fi
done

mv "$tmp" "$out"
trap - EXIT
chmod 600 "$out"
echo "wrote $out from $example: generated POSTGRES_PASSWORD APP_USER_PASSWORD AGENT_RO_PASSWORD" \
  "TELEMETRY_WRITER_PASSWORD; rebuilt AGENT_RO_DATABASE_URL TELEMETRY_DATABASE_URL" \
  "APP_DATABASE_URL; ANTHROPIC_API_KEY $([ "$drop_key" = 1 ] && echo removed || echo empty)"
