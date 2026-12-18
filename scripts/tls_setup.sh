#!/usr/bin/env bash
# HTTPS for Seafile and /memories on the Pi's Tailscale name (https://<pi>.<tailnet>.ts.net),
# with certificates from Let's Encrypt through Tailscale, renewed automatically.
#
#   sudo ./scripts/tls_setup.sh --dry-run     # show what would change, change nothing
#   sudo ./scripts/tls_setup.sh               # set it up
#   sudo ./scripts/tls_setup.sh --undo        # back to plain http
#
# Options:
#   --seafile-dir DIR   Seafile's compose folder (holds its .env and caddy.yml); default: found
#                       from the running seafile-caddy container
#   --memories-dir DIR  this service's compose folder; default: the folder above this script
#   --no-restart        write the files only; restart the containers yourself
#   --dry-run           print the changes instead of making them
#   --undo              go back to http (keeps the backups this script made)
#
# How: Seafile's Caddy (caddy-docker-proxy) gets certificates for *.ts.net names from the
# Pi's own Tailscale daemon, and renews them, once it can reach its socket. So the script
#   1. checks that HTTPS certificates are on for the tailnet (Tailscale admin console: DNS),
#      by asking tailscale for the certificate once;
#   2. adds caddy-tailscale.yml to Seafile's compose files: the Tailscale socket mounted
#      into the caddy container;
#   3. sets SEAFILE_SERVER_PROTOCOL=https in Seafile's .env, and SEAFILE_SERVER_PROTOCOL=https
#      plus SEAFILE_URL=https://<name> in this service's .env;
#   4. recreates the containers and checks https://<name> with certificate checking on.
# Every .env it changes is first copied to .env.bak-<date>. Safe to run again.
#
# Afterwards: point the phone apps and the browser at https://<name>; plain http is
# redirected. The admin console can then be installed as an app.
set -euo pipefail

DOCKER=${DOCKER:-docker}
TAILSCALE=${TAILSCALE:-tailscale}
CURL=${CURL:-curl}
CADDY_CONTAINER=${CADDY_CONTAINER:-seafile-caddy}
SOCKET=/var/run/tailscale/tailscaled.sock
OVERRIDE=caddy-tailscale.yml

SEAFILE_DIR=""
MEMORIES_DIR="$(cd "$(dirname "$0")/.." && pwd)"
RESTART=1
DRY=0
UNDO=0
while [ $# -gt 0 ]; do
  case "$1" in
    --seafile-dir) SEAFILE_DIR="${2:-}"; shift 2 ;;
    --memories-dir) MEMORIES_DIR="${2:-}"; shift 2 ;;
    --no-restart) RESTART=0; shift ;;
    --dry-run) DRY=1; shift ;;
    --undo) UNDO=1; shift ;;
    -h|--help) sed -n '2,32p' "$0"; exit 0 ;;
    *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
  esac
done

say() { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
run() { if [ "$DRY" = 1 ]; then say "  would run: $*"; else "$@"; fi; }

if [ "$DRY" = 0 ] && [ "$(id -u)" != 0 ] && [ -z "${TLS_SETUP_NO_ROOT:-}" ]; then
  die "run it with sudo (it edits the compose folders and asks tailscaled for a certificate)"
fi

# -- .env helpers ---------------------------------------------------------------------------

env_get() {  # file key -> value without quotes ("" when missing)
  local line
  line=$(grep -E "^[[:space:]]*$2=" "$1" | tail -n 1 || true)
  line=${line#*=}
  line=${line%%[[:space:]]#*}
  line=${line%"${line##*[![:space:]]}"}
  line=${line#\'}; line=${line%\'}; line=${line#\"}; line=${line%\"}
  printf '%s' "$line"
}

BACKED_UP=""
backup() {
  case " $BACKED_UP " in *" $1 "*) return ;; esac
  BACKED_UP="$BACKED_UP $1"
  local b
  b="$1.bak-$(date +%Y%m%d-%H%M%S)"
  run cp -p "$1" "$b"
  [ "$DRY" = 1 ] || say "  backup: $b"
}

env_set() {  # file key value
  local file=$1 key=$2 value=$3 old
  old=$(env_get "$file" "$key")
  local bare=${value#\'}; bare=${bare%\'}
  if grep -qE "^[[:space:]]*$key=" "$file" && [ "$old" = "$bare" ]; then
    say "  $file: $key already $value"
    return
  fi
  backup "$file"
  say "  $file: $key=$value${old:+ (was $old)}"
  [ "$DRY" = 1 ] && return
  if grep -qE "^[[:space:]]*$key=" "$file"; then
    local tmp
    tmp=$(mktemp)
    awk -v k="$key" -v v="$value" '
      $0 ~ "^[[:space:]]*" k "=" { if (!done) { print k "=" v; done = 1 }; next } { print }' "$file" > "$tmp"
    cat "$tmp" > "$file"   # keeps the file's owner and mode (600)
    rm -f "$tmp"
  else
    printf '%s=%s\n' "$key" "$value" >> "$file"
  fi
}

compose_files_with() {  # current COMPOSE_FILE value, add|remove -> new value
  local cur=$1 action=$2 out="" f
  IFS=',' read -r -a parts <<< "$cur"
  for f in "${parts[@]}"; do
    f=$(printf '%s' "$f" | tr -d '[:space:]')
    [ -z "$f" ] || [ "$f" = "$OVERRIDE" ] && continue
    out="${out:+$out,}$f"
  done
  [ "$action" = add ] && out="${out:+$out,}$OVERRIDE"
  printf '%s' "$out"
}

# -- find things --------------------------------------------------------------------------------

step "Finding Seafile's compose folder"
CADDY_SERVICE=caddy
CONFIG_FILES=""
if $DOCKER inspect "$CADDY_CONTAINER" >/dev/null 2>&1; then
  CADDY_SERVICE=$($DOCKER inspect -f '{{index .Config.Labels "com.docker.compose.service"}}' "$CADDY_CONTAINER")
  CONFIG_FILES=$($DOCKER inspect -f '{{index .Config.Labels "com.docker.compose.project.config_files"}}' "$CADDY_CONTAINER")
  if [ -z "$SEAFILE_DIR" ]; then
    SEAFILE_DIR=$($DOCKER inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$CADDY_CONTAINER")
  fi
fi
[ -n "$SEAFILE_DIR" ] || die "no running $CADDY_CONTAINER container: give --seafile-dir (the folder with Seafile's .env and caddy.yml)"
[ -f "$SEAFILE_DIR/.env" ] || die "$SEAFILE_DIR/.env not found: give --seafile-dir"
[ -f "$MEMORIES_DIR/.env" ] || die "$MEMORIES_DIR/.env not found: give --memories-dir"
[ "$(cd "$SEAFILE_DIR" && pwd)" != "$(cd "$MEMORIES_DIR" && pwd)" ] || die "--seafile-dir and --memories-dir are the same folder"
say "  Seafile:  $SEAFILE_DIR (caddy service: $CADDY_SERVICE)"
say "  Memories: $MEMORIES_DIR"

HOST=$(env_get "$SEAFILE_DIR/.env" SEAFILE_SERVER_HOSTNAME)
[ -n "$HOST" ] || die "SEAFILE_SERVER_HOSTNAME is not set in $SEAFILE_DIR/.env"
COMPOSE_FILE_NOW=$(env_get "$SEAFILE_DIR/.env" COMPOSE_FILE)
[ -n "$COMPOSE_FILE_NOW" ] || die "COMPOSE_FILE is not set in $SEAFILE_DIR/.env (expected e.g. 'seafile-server.yml,caddy.yml')"

restart_all() {
  [ "$RESTART" = 1 ] || { say "  --no-restart: run 'docker compose up -d' in both folders yourself"; return; }
  step "Recreating the containers"
  run sh -c "cd '$SEAFILE_DIR' && $DOCKER compose up -d"
  local profile=""
  if $DOCKER compose --project-directory "$MEMORIES_DIR" --profile llm ps --services --status running 2>/dev/null | grep -qx curator; then
    profile="--profile llm"
  fi
  run sh -c "cd '$MEMORIES_DIR' && $DOCKER compose $profile up -d"
}

# -- undo ---------------------------------------------------------------------------------------

if [ "$UNDO" = 1 ]; then
  step "Back to http"
  env_set "$SEAFILE_DIR/.env" COMPOSE_FILE "'$(compose_files_with "$COMPOSE_FILE_NOW" remove)'"
  env_set "$SEAFILE_DIR/.env" SEAFILE_SERVER_PROTOCOL http
  env_set "$MEMORIES_DIR/.env" SEAFILE_SERVER_PROTOCOL http
  env_set "$MEMORIES_DIR/.env" SEAFILE_URL "http://$HOST"
  [ -f "$SEAFILE_DIR/$OVERRIDE" ] && run rm -f "$SEAFILE_DIR/$OVERRIDE"
  restart_all
  say ""
  say "Done: Seafile answers on http://$HOST again. Point the apps back at http://."
  exit 0
fi

# -- checks -----------------------------------------------------------------------------------------

step "Checking Tailscale"
command -v "$TAILSCALE" >/dev/null 2>&1 || die "tailscale is not installed on this machine"
[ -S "$SOCKET" ] || [ -n "${TLS_SETUP_NO_SOCKET_CHECK:-}" ] || die "$SOCKET not found: is tailscaled running?"
STATUS=$($TAILSCALE status --json) || die "tailscale status failed: is this machine logged in? (sudo tailscale up)"
NAME=$(printf '%s' "$STATUS" | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' 2>/dev/null) \
  || NAME=$(printf '%s' "$STATUS" | grep -o '"DNSName": *"[^"]*"' | head -n 1 | sed 's/.*"\([^"]*\)"$/\1/; s/\.$//')
[ -n "$NAME" ] || die "could not read this machine's Tailscale name (tailscale status --json)"
say "  this machine: $NAME"
case "$NAME" in *.ts.net) ;; *) die "the Tailscale name $NAME does not end in .ts.net: turn on MagicDNS in the Tailscale admin console" ;; esac
if [ "$HOST" != "$NAME" ]; then
  die "SEAFILE_SERVER_HOSTNAME in $SEAFILE_DIR/.env is $HOST, but this machine's Tailscale name is $NAME.
Certificates are only issued for $NAME. Set SEAFILE_SERVER_HOSTNAME=$NAME (in both .env files) and run this again."
fi
MEM_HOST=$(env_get "$MEMORIES_DIR/.env" SEAFILE_SERVER_HOSTNAME)
[ -z "$MEM_HOST" ] || [ "$MEM_HOST" = "$NAME" ] || die "SEAFILE_SERVER_HOSTNAME in $MEMORIES_DIR/.env is $MEM_HOST, not $NAME: make both the same first"

# Seafile's site address is the `caddy:` label in Seafile's own compose files (seafile-server.yml),
# which this script does not edit. It must take the protocol from SEAFILE_SERVER_PROTOCOL, as
# Seafile ships it; a typed-out http:// address would ignore the change below.
step "Checking the caddy label in Seafile's compose files"
if [ -z "$CONFIG_FILES" ]; then
  CONFIG_FILES=$(env_get "$SEAFILE_DIR/.env" COMPOSE_FILE | tr ',' '\n' | sed "s|^|$SEAFILE_DIR/|" | paste -sd, -)
fi
SITE_LABELS=""
IFS=',' read -r -a files <<< "$CONFIG_FILES"
for f in "${files[@]}"; do
  case "$f" in /*) ;; *) f="$SEAFILE_DIR/$f" ;; esac
  [ "$(basename "$f")" = "$OVERRIDE" ] && continue
  [ -f "$f" ] || continue
  # `caddy: <address>` or `- caddy=<address>` (not caddy.reverse_proxy and the like, not a service name)
  found=$(grep -nE '^[[:space:]]*(-[[:space:]]*)?["'"'"']?caddy["'"'"']?[[:space:]]*[:=][[:space:]]*[^[:space:]#]' "$f" | sed "s|^|$f:|" || true)
  [ -n "$found" ] && SITE_LABELS="${SITE_LABELS:+$SITE_LABELS
}$found"
done
if [ -z "$SITE_LABELS" ]; then
  say "  no 'caddy:' site label found in: $CONFIG_FILES"
  say "  (going on; the check after the restart shows whether Caddy took https)"
else
  printf '%s\n' "$SITE_LABELS" | sed 's/^/  /'
  fixed=$(printf '%s\n' "$SITE_LABELS" | grep -v -e 'SEAFILE_SERVER_PROTOCOL' -e 'https://' || true)
  if [ -n "$fixed" ]; then
    die "this site label has its address typed out, so changing SEAFILE_SERVER_PROTOCOL would not reach Caddy:
$fixed
Edit that line in Seafile's compose file (this script leaves it alone) to read
    caddy: \${SEAFILE_SERVER_PROTOCOL:-http}://\${SEAFILE_SERVER_HOSTNAME}
or type https://$NAME there yourself, then run this again."
  fi
  say "  ok: the address follows SEAFILE_SERVER_PROTOCOL (or is https already)"
fi

step "Checking that the tailnet hands out HTTPS certificates"
if [ "$DRY" = 1 ]; then
  say "  would run: $TAILSCALE cert $NAME (into a temporary folder, deleted afterwards)"
else
  CERT_TMP=$(mktemp -d)
  chmod 700 "$CERT_TMP"
  if ! out=$($TAILSCALE cert --cert-file "$CERT_TMP/cert.pem" --key-file "$CERT_TMP/key.pem" "$NAME" 2>&1); then
    rm -rf "$CERT_TMP"
    printf '%s\n' "$out" >&2
    die "Tailscale gave no certificate. In the Tailscale admin console, DNS page: turn on MagicDNS and
'HTTPS Certificates', then run this again. (The name $NAME is published in the public certificate logs.)"
  fi
  rm -rf "$CERT_TMP"
  say "  ok: a certificate for $NAME was issued (tailscaled keeps it and renews it)"
fi

# -- changes ----------------------------------------------------------------------------------------

step "Mounting the Tailscale socket into Seafile's Caddy"
OVERRIDE_TEXT="# Written by OrangeDrive's scripts/tls_setup.sh: lets Caddy get and renew the
# https://$NAME certificate from this machine's Tailscale daemon.
services:
  $CADDY_SERVICE:
    volumes:
      - $SOCKET:$SOCKET
"
if [ -f "$SEAFILE_DIR/$OVERRIDE" ] && printf '%s' "$OVERRIDE_TEXT" | cmp -s - "$SEAFILE_DIR/$OVERRIDE"; then
  say "  $SEAFILE_DIR/$OVERRIDE already there"
elif [ "$DRY" = 1 ]; then
  say "  would write $SEAFILE_DIR/$OVERRIDE:"
  printf '%s' "$OVERRIDE_TEXT" | sed 's/^/    /'
else
  printf '%s' "$OVERRIDE_TEXT" > "$SEAFILE_DIR/$OVERRIDE"
  say "  wrote $SEAFILE_DIR/$OVERRIDE"
fi
env_set "$SEAFILE_DIR/.env" COMPOSE_FILE "'$(compose_files_with "$COMPOSE_FILE_NOW" add)'"

step "Switching to https"
env_set "$SEAFILE_DIR/.env" SEAFILE_SERVER_PROTOCOL https
env_set "$MEMORIES_DIR/.env" SEAFILE_SERVER_PROTOCOL https
env_set "$MEMORIES_DIR/.env" SEAFILE_URL "https://$NAME"

restart_all

# -- check ----------------------------------------------------------------------------------------------

if [ "$DRY" = 0 ] && [ "$RESTART" = 1 ]; then
  step "Checking the site addresses Caddy was given"
  bad=0
  for c in $($DOCKER ps --filter label=caddy --format '{{.Names}}'); do
    site=$($DOCKER inspect -f '{{index .Config.Labels "caddy"}}' "$c")
    case "$site" in
      *"$NAME"*) case "$site" in https://*) say "  $c: $site" ;; *) say "  $c: $site  <- not https"; bad=1 ;; esac ;;
    esac
  done
  [ "$bad" = 0 ] || die "a container still gives Caddy an http address (above): check its caddy label, then run this again"
  step "Checking https://$NAME (certificate checked)"
  ok=0
  for _ in $(seq 1 30); do
    code=$($CURL -sS -o /dev/null -w '%{http_code}' --max-time 10 --resolve "$NAME:443:127.0.0.1" \
      "https://$NAME/memories/v1/health/live" 2>/dev/null || true)
    if [ -n "$code" ] && [ "$code" != 000 ]; then ok=1; break; fi
    sleep 3
  done
  if [ "$ok" = 1 ]; then
    say "  ok: https://$NAME answers with a valid certificate (HTTP $code)"
  else
    say "  no valid https answer yet. Look at: docker logs --tail 50 $CADDY_CONTAINER"
    say "  (the first certificate can take a minute; run this script again to re-check)"
    exit 1
  fi
fi

cat <<EOF

Done.
  Seafile:        https://$NAME
  Admin console:  https://$NAME/memories/admin/   (Install app now works)
Next:
  - In the phone apps and the Seafile clients, change the server to https://$NAME.
  - Seafile web, System Admin > Settings: SERVICE_URL and FILE_SERVER_ROOT empty, or https://$NAME.
  - Undo: sudo $0 --undo
EOF
