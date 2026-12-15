#!/usr/bin/env bash
# Check the Pi and everything running on it for packages with known vulnerabilities.
#
#   sudo ./scripts/security_check.sh             # host packages + every running container's image
#   sudo ./scripts/security_check.sh IMAGE ...   # only these images (plus the host)
#
# Options:
#   --all-severities   also list LOW and MEDIUM (default: HIGH and CRITICAL)
#   --no-pip-audit     skip the second opinion on the memories image's Python packages
#
# What it checks:
#   1. The host (Armbian / Debian): packages with an update waiting, and whether
#      unattended-upgrades installs security updates by itself.
#   2. Each image: Debian and Python packages, with Trivy (run from its own image, so nothing
#      is installed on the Pi; its database is kept in the Docker volume trivy-cache).
#   3. The memories image's Python packages again with pip-audit (PyPI's advisory database).
#
# Exit code 0: nothing that has a fix is left. 1: something can be fixed now (see the hints).
# Findings with no fix released yet are counted, not failed: nothing to do but rebuild later.
set -uo pipefail

SEVERITY=HIGH,CRITICAL
PIP_AUDIT=1
IMAGES=()
while [ $# -gt 0 ]; do
  case "$1" in
    --all-severities) SEVERITY=LOW,MEDIUM,HIGH,CRITICAL; shift ;;
    --no-pip-audit) PIP_AUDIT=0; shift ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    -*) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
    *) IMAGES+=("$1"); shift ;;
  esac
done

if ! docker info >/dev/null 2>&1; then
  echo "cannot talk to Docker: run with sudo" >&2
  exit 1
fi

FIXABLE=0
say() { printf '\n== %s\n' "$*"; }

# -- 1. host --------------------------------------------------------------------------------

say "host packages"
if command -v apt-get >/dev/null; then
  apt-get update -qq >/dev/null 2>&1 || echo "  (could not refresh the package lists; showing the last known state)"
  waiting="$(apt list --upgradable 2>/dev/null | grep -c upgradable || true)"
  security="$(apt list --upgradable 2>/dev/null | grep -c -- '-security' || true)"
  if [ "${waiting:-0}" -gt 0 ]; then
    echo "  $waiting packages have an update ($security of them security updates)."
    echo "  Fix: sudo apt-get upgrade   (a kernel update needs a reboot afterwards)"
    FIXABLE=1
  else
    echo "  all packages are up to date"
  fi
  if [ -f /var/run/reboot-required ]; then
    echo "  a reboot is waiting to finish an earlier update: sudo reboot"
  fi
  if dpkg -s unattended-upgrades >/dev/null 2>&1 \
     && grep -qs 'Unattended-Upgrade "1"' /etc/apt/apt.conf.d/20auto-upgrades; then
    echo "  unattended-upgrades is on: security updates install themselves daily"
  else
    echo "  unattended-upgrades is off. To install security updates automatically:"
    echo "    sudo apt-get install unattended-upgrades && sudo dpkg-reconfigure -plow unattended-upgrades"
  fi
else
  echo "  not a Debian-based system: skipped"
fi

# -- 2. images ------------------------------------------------------------------------------

if [ ${#IMAGES[@]} -eq 0 ]; then
  mapfile -t IMAGES < <(docker ps --format '{{.Image}}' | sort -u)
fi
if [ ${#IMAGES[@]} -eq 0 ]; then
  say "images"
  echo "  no containers are running"
fi

TRIVY=(docker run --rm -v /var/run/docker.sock:/var/run/docker.sock:ro -v trivy-cache:/root/.cache
       aquasec/trivy:latest)
docker pull -q aquasec/trivy:latest >/dev/null 2>&1 || true

# Findings checked by hand and found not to apply to the memories image (each with its reason).
IGNORE_FILE="$(cd "$(dirname "$0")/.." && pwd)/.trivyignore.yaml"

for img in "${IMAGES[@]}"; do
  say "image $img"
  ignore=()
  case "$img" in
    memories*) [ -f "$IGNORE_FILE" ] && ignore=(--ignorefile /trivyignore.yaml) ;;
  esac
  trivy_img=("${TRIVY[@]}")
  [ ${#ignore[@]} -gt 0 ] && trivy_img=(docker run --rm -v /var/run/docker.sock:/var/run/docker.sock:ro
    -v trivy-cache:/root/.cache -v "$IGNORE_FILE:/trivyignore.yaml:ro" aquasec/trivy:latest)
  # Only what can be fixed now; exit code 1 when there is some.
  if "${trivy_img[@]}" image -q --scanners vuln --severity "$SEVERITY" --ignore-unfixed "${ignore[@]}" \
       --exit-code 1 --format table "$img"; then
    echo "  nothing at $SEVERITY with a fix available"
  else
    FIXABLE=1
    case "$img" in
      memories*) echo "  Fix: git pull, then docker compose build --pull && docker compose up -d" ;;
      *) echo "  Fix: docker compose pull, then docker compose up -d (in the folder of the compose file that runs it)" ;;
    esac
  fi
  unfixed="$("${trivy_img[@]}" image -q --scanners vuln --severity "$SEVERITY" "${ignore[@]}" --format json "$img" 2>/dev/null \
    | grep -c '"VulnerabilityID"' || true)"
  echo "  $SEVERITY findings in total, including those with no fix released yet: ${unfixed:-?}"
done

# -- 3. pip-audit on the memories image ---------------------------------------------------------

if [ "$PIP_AUDIT" = 1 ]; then
  for img in "${IMAGES[@]}"; do
    case "$img" in memories*) ;; *) continue ;; esac
    say "Python packages in $img (pip-audit)"
    # A throwaway container: pip-audit is installed there and gone afterwards.
    if docker run --rm --entrypoint sh "$img" -c \
         'pip install --user -q --disable-pip-version-check pip-audit >/dev/null 2>&1 && ~/.local/bin/pip-audit --desc off'; then
      :
    else
      FIXABLE=1
      echo "  Fix: update the pins in requirements.txt (or git pull if they are fixed upstream) and rebuild"
    fi
  done
fi

say "result"
if [ "$FIXABLE" = 0 ]; then
  echo "  nothing that has a fix is left"
else
  echo "  some packages can be updated now: see the Fix lines above"
fi
exit "$FIXABLE"
