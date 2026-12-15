#!/usr/bin/env bash
# Firewall for the Pi: UFW for the host, plus rules Docker respects for published ports.
#
#   sudo ./scripts/firewall.sh                  # web from the home network and Tailscale (default)
#   sudo ./scripts/firewall.sh --web tailscale  # web only over Tailscale
#   sudo ./scripts/firewall.sh --web public     # web from anywhere (router forwards 80/443)
#   sudo ./scripts/firewall.sh --dry-run        # print what would be done, change nothing
#
# Options:
#   --web lan|tailscale|public   who may open Seafile and /memories (Caddy, ports 80/443)
#   --lan CIDR                   home network; default: the one on the default-route interface
#   --ssh-keys-only              also turn off SSH password logins (only if you have a key set up)
#   --no-fail2ban                skip fail2ban (bans IPs after repeated failed SSH logins)
#   --dry-run                    print the commands instead of running them
#
# Why the Docker part: Docker writes its own iptables rules for published ports, and those
# skip UFW's rules. Rules in the DOCKER-USER chain are the ones Docker respects, so the
# --web choice is written there (in /etc/ufw/after.rules, between the ORANGEDRIVE markers).
#
# Safe to run again: it only adds rules it is missing and rewrites its own blocks.
# Existing SSH sessions are never cut; new SSH logins stay open from the home network,
# Tailscale and the address you are connected from now.
set -euo pipefail

WEB=lan
LAN=""
KEYS_ONLY=0
FAIL2BAN=1
DRY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --web) WEB="${2:-}"; shift 2 ;;
    --lan) LAN="${2:-}"; shift 2 ;;
    --ssh-keys-only) KEYS_ONLY=1; shift ;;
    --no-fail2ban) FAIL2BAN=0; shift ;;
    --dry-run) DRY=1; shift ;;
    -h|--help) sed -n '2,25p' "$0"; exit 0 ;;
    *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
  esac
done
case "$WEB" in lan|tailscale|public) ;; *) echo "--web must be lan, tailscale or public" >&2; exit 2 ;; esac

if [ "$DRY" = 0 ] && [ "$(id -u)" -ne 0 ]; then
  echo "run with sudo (or add --dry-run to see what it would do)" >&2
  exit 1
fi

say() { printf '\n== %s\n' "$*"; }
run() {
  if [ "$DRY" = 1 ]; then printf '  would run: %s\n' "$*"; else "$@"; fi
}
# Write a file (stdin) only when its content changes; prints whether it did.
put_file() {
  local path="$1" tmp
  tmp="$(mktemp)"
  cat >"$tmp"
  if [ -f "$path" ] && cmp -s "$tmp" "$path"; then
    echo "  $path: unchanged"
  elif [ "$DRY" = 1 ]; then
    echo "  would write $path:"; sed 's/^/    | /' "$tmp"
  else
    install -m 644 "$tmp" "$path"; echo "  wrote $path"
  fi
  rm -f "$tmp"
}

# -- what this machine looks like ------------------------------------------------------

WAN_IF="$(ip -o -4 route show default | awk '{print $5; exit}')"
if [ -z "$WAN_IF" ]; then echo "no default route: is the network up?" >&2; exit 1; fi
if [ -z "$LAN" ]; then
  LAN="$(ip -o -4 route show dev "$WAN_IF" proto kernel scope link | awk '{print $1; exit}')"
fi
if [ -z "$LAN" ]; then echo "could not find the home network; pass --lan 192.168.1.0/24" >&2; exit 1; fi
SSH_PORT="$( (sshd -T 2>/dev/null || true) | awk '$1 == "port" {print $2; exit}')"
SSH_PORT="${SSH_PORT:-22}"
HAS_TS=0
ip link show tailscale0 >/dev/null 2>&1 && HAS_TS=1
# Who is connected over SSH right now (their new logins must keep working too).
SSH_PEERS="$(ss -Htn state established "( sport = :$SSH_PORT )" 2>/dev/null \
  | awk '{print $4}' | sed -E 's/^\[?(.*)\]?:[0-9]+$/\1/; s/^::ffff://' | sort -u || true)"

echo "network interface: $WAN_IF, home network: $LAN, SSH port: $SSH_PORT"
echo "Tailscale: $([ $HAS_TS = 1 ] && echo found || echo 'not found (rules for it are added anyway)')"
echo "web (80/443) open to: $WEB"
[ -n "$SSH_PEERS" ] && echo "current SSH clients: $(echo "$SSH_PEERS" | tr '\n' ' ')"
if [ "$WEB" = tailscale ] && [ $HAS_TS = 0 ]; then
  echo "WARNING: --web tailscale without Tailscale running: nobody will reach Seafile." >&2
fi

# -- packages ---------------------------------------------------------------------------

say "packages"
need=()
command -v ufw >/dev/null || need+=(ufw)
if [ "$FAIL2BAN" = 1 ]; then
  command -v fail2ban-client >/dev/null || need+=(fail2ban)
  # backend = systemd (Debian has no /var/log/auth.log by default) needs this module.
  dpkg -s python3-systemd >/dev/null 2>&1 || need+=(python3-systemd)
fi
if [ ${#need[@]} -gt 0 ]; then
  run apt-get update
  run env DEBIAN_FRONTEND=noninteractive apt-get install -y "${need[@]}"
else
  echo "  ufw$([ "$FAIL2BAN" = 1 ] && echo ' and fail2ban') already installed"
fi
if [ "$DRY" = 1 ] && ! command -v ufw >/dev/null; then
  echo "  (ufw is not installed yet: the rest is shown as it would run)"
fi

# -- host rules (UFW) -------------------------------------------------------------------

say "host rules"
run ufw default deny incoming
run ufw default allow outgoing
run ufw allow from "$LAN" to any port "$SSH_PORT" proto tcp comment 'SSH from the home network'
run ufw allow in on tailscale0 comment 'Tailscale'
for ip in $SSH_PEERS; do
  case "$ip" in 127.*|::1) continue ;; esac
  run ufw allow from "$ip" to any port "$SSH_PORT" proto tcp comment 'SSH: the client that ran firewall.sh'
done
# 80/443 as UFW sees them (for clarity in `ufw status`; Docker's own path is handled below).
# Rules of the other --web choices are removed, so switching leaves nothing behind.
[ "$WEB" = public ] || run ufw delete allow 80,443/tcp >/dev/null 2>&1 || true
[ "$WEB" = lan ] || run ufw delete allow from "$LAN" to any port 80,443 proto tcp >/dev/null 2>&1 || true
case "$WEB" in
  public) run ufw allow 80,443/tcp comment 'Caddy (Seafile, /memories)' ;;
  lan) run ufw allow from "$LAN" to any port 80,443 proto tcp comment 'Caddy from the home network' ;;
  tailscale) : ;;  # tailscale0 is already allowed
esac

# -- published Docker ports (DOCKER-USER) ------------------------------------------------

say "Docker published ports"
AFTER=/etc/ufw/after.rules
block="$(mktemp)"
{
  echo "# BEGIN ORANGEDRIVE (written by scripts/firewall.sh; edit there, not here)"
  echo "*filter"
  echo ":DOCKER-USER - [0:0]"
  echo "-A DOCKER-USER -m conntrack --ctstate RELATED,ESTABLISHED -j RETURN"
  case "$WEB" in
    public)
      echo "-A DOCKER-USER -j RETURN" ;;
    lan)
      # New connections that arrive on the network card from outside the home network are dropped.
      echo "-A DOCKER-USER -i $WAN_IF -s $LAN -j RETURN"
      echo "-A DOCKER-USER -i $WAN_IF -m conntrack --ctstate NEW -j DROP" ;;
    tailscale)
      echo "-A DOCKER-USER -i $WAN_IF -m conntrack --ctstate NEW -j DROP" ;;
  esac
  echo "-A DOCKER-USER -j RETURN"
  echo "COMMIT"
  echo "# END ORANGEDRIVE"
} >"$block"
if [ "$DRY" = 1 ]; then
  echo "  would put this block at the end of $AFTER (replacing an older one):"
  sed 's/^/    | /' "$block"
elif [ -f "$AFTER" ]; then
  # Keep everything outside our markers, then append the current block.
  sed '/^# BEGIN ORANGEDRIVE/,/^# END ORANGEDRIVE/d' "$AFTER" | cat - "$block" | put_file "$AFTER"
else
  echo "  $AFTER not found: is ufw installed?" >&2
  exit 1
fi
rm -f "$block"

# -- fail2ban ---------------------------------------------------------------------------

if [ "$FAIL2BAN" = 1 ]; then
  say "fail2ban"
  put_file /etc/fail2ban/jail.d/orangedrive.conf <<EOF
# Written by scripts/firewall.sh. Bans an address for an hour after 5 failed SSH logins in 10 minutes.
[sshd]
enabled = true
port = $SSH_PORT
backend = systemd
maxretry = 5
findtime = 10m
bantime = 1h
ignoreip = 127.0.0.1/8 ::1 $LAN 100.64.0.0/10
EOF
  run systemctl enable --now fail2ban
  run systemctl restart fail2ban
fi

# -- SSH: keys only (opt-in) ------------------------------------------------------------

if [ "$KEYS_ONLY" = 1 ]; then
  say "SSH keys only"
  owner="${SUDO_USER:-root}"
  home="$(getent passwd "$owner" | cut -d: -f6)"
  if [ ! -s "$home/.ssh/authorized_keys" ]; then
    echo "  skipped: $owner has no ~/.ssh/authorized_keys. Copy a key first (ssh-copy-id), then run again." >&2
  else
    put_file /etc/ssh/sshd_config.d/50-orangedrive.conf <<'EOF'
# Written by scripts/firewall.sh --ssh-keys-only
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
EOF
    if [ "$DRY" = 0 ]; then
      sshd -t && systemctl reload ssh
    else
      echo "  would run: sshd -t && systemctl reload ssh"
    fi
  fi
fi

# -- on -----------------------------------------------------------------------------------

say "turning the firewall on"
run ufw --force enable
run ufw reload
if [ "$DRY" = 0 ]; then
  ufw status verbose
  echo
  echo "DOCKER-USER chain (what Docker's published ports obey):"
  iptables -S DOCKER-USER 2>/dev/null || echo "  (not loaded yet: Docker adds the jump to it when it starts)"
fi

cat <<EOF

Done. Before you close this SSH session, log in from a second terminal to check you still can.
If you can't, run here: sudo ufw disable
From another machine, check what is open:  nmap -Pn <pi address>
Expect $SSH_PORT (from the home network) and, for --web $WEB, 80/443 $(
  case "$WEB" in public) echo "from anywhere" ;; lan) echo "from the home network and Tailscale" ;; tailscale) echo "only over Tailscale" ;; esac).
EOF
