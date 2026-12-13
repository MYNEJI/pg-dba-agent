#!/usr/bin/env bash
# Check that the built `app` image contains no secret from .env: not in any file of the
# image filesystem, not in its config (Env, Cmd, Labels), not in its build history.
# Values are read from .env into shell variables and never printed.
#
# Usage (after `docker compose build app`): bash scripts/check-image-secrets.sh
set -euo pipefail

IMAGE="${1:-pg-dba-agent-app}"
ENV_FILE="${ENV_FILE:-.env}"
SECRETS=(ANTHROPIC_API_KEY POSTGRES_PASSWORD APP_USER_PASSWORD AGENT_RO_PASSWORD TELEMETRY_WRITER_PASSWORD)

value_of() {
  # Last assignment wins, like docker compose; strips optional surrounding quotes.
  sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1 | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/"
}

container=$(docker create "$IMAGE")
trap 'docker rm -f "$container" >/dev/null' EXIT
fs_dump=$(mktemp)
trap 'docker rm -f "$container" >/dev/null; rm -f "$fs_dump"' EXIT
docker export "$container" >"$fs_dump"
meta=$(docker image inspect "$IMAGE"; docker history --no-trunc "$IMAGE")

failed=0
checked=0
for name in "${SECRETS[@]}"; do
  value=$(value_of "$name")
  if [ "${#value}" -lt 8 ]; then
    echo "skip  $name (not set in $ENV_FILE or shorter than 8 characters)"
    continue
  fi
  checked=$((checked + 1))
  if grep -qaF -- "$value" "$fs_dump"; then
    echo "FAIL  $name found in the image filesystem"; failed=1
  elif grep -qF -- "$value" <<<"$meta"; then
    echo "FAIL  $name found in the image config or history"; failed=1
  else
    echo "ok    $name not in the image"
  fi
done

if docker run --rm --entrypoint sh "$IMAGE" -c 'test -e /app/.env'; then
  echo "FAIL  /app/.env exists in the image"; failed=1
else
  echo "ok    no /app/.env in the image"
fi

echo "checked $checked secrets in $IMAGE"
exit "$failed"
