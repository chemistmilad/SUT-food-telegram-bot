#!/usr/bin/env sh
#
# Start the stack and decide whether the ngrok tunnel is needed.
#
#   NGROK_DOMAIN set      -> start with the "ngrok" profile (pulls/runs ngrok)
#   NGROK_DOMAIN empty    -> own domain / reverse proxy mode: the ngrok
#                            service is never pulled or started
#
# Any extra arguments are forwarded to `docker compose up` (e.g. --build).
set -eu
cd "$(dirname "$0")"

# Read a single key from .env without sourcing it: values may contain spaces,
# '#' or shell metacharacters, and sourcing would execute them.
read_env() {
  key=$1
  [ -f .env ] || return 0
  sed -n "s/^[[:space:]]*${key}[[:space:]]*=[[:space:]]*//p" .env \
    | tail -n 1 \
    | sed -e 's/[[:space:]]*$//' -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//"
}

ngrok_domain=$(read_env NGROK_DOMAIN)

if [ -n "$ngrok_domain" ]; then
  echo "start.sh: NGROK_DOMAIN is set -> starting with the ngrok profile" >&2
  exec docker compose --profile ngrok up -d "$@"
fi

echo "start.sh: NGROK_DOMAIN is empty -> own domain mode, ngrok will not run" >&2
# Remove an ngrok container left over from a previous ngrok-based run so the
# tunnel does not keep forwarding to the webhook after switching domains.
docker compose --profile ngrok rm -sf ngrok >/dev/null 2>&1 || true
exec docker compose up -d "$@"
